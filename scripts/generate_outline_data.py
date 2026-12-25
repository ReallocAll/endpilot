"""Generate the 2225 vanilla outline and collision tables from EndstoneMC/bedrock-data."""

import argparse
from ast import literal_eval
from collections import Counter, defaultdict
from itertools import chain, product
import json
from math import isclose, isfinite
from pathlib import Path
import re

from bedrock_source import SOURCE_REVISION, load_json
from generate_harvest_data import parse_properties


DATA = Path(__file__).resolve().parents[1] / "src/endpilot/data/v2225"
_LIQUIDS = {"minecraft:water", "minecraft:flowing_water", "minecraft:lava", "minecraft:flowing_lava"}
_DYNAMIC = {
    "minecraft:piston", "minecraft:sticky_piston", "minecraft:piston_arm_collision",
    "minecraft:sticky_piston_arm_collision", "minecraft:moving_block",  # Moving/extended geometry.
}
_AIR, _UNRESOLVED, _UNRESOLVED_OVERHANG = range(3)
_UNIT_COLLISION = [[0, 0, 0, 1, 1, 1]]
_WOOL_CARPET_COLLISION = [[0, 0, 0, 1, 0.0625, 1]]
_WOOL_CARPETS = frozenset(f"{color}_carpet" for color in (
    "black", "blue", "brown", "cyan", "gray", "green", "light_blue", "light_gray",
    "lime", "magenta", "orange", "pink", "purple", "red", "white", "yellow",
))
_SOLID_BLOCKS = frozenset("""
    amethyst_block andesite barrier bedrock blackstone brick_block calcite carved_pumpkin chiseled_deepslate chiseled_nether_bricks
    chiseled_polished_blackstone chiseled_quartz_block chiseled_red_sandstone chiseled_sandstone
    chiseled_stone_bricks chiseled_tuff chiseled_tuff_bricks clay coal_block coarse_dirt cobbled_deepslate
    cobblestone copper_block cracked_deepslate_bricks
    cracked_deepslate_tiles cracked_nether_bricks cracked_polished_blackstone_bricks cracked_stone_bricks
    crimson_stem crying_obsidian deepslate deepslate_bricks deepslate_tiles diamond_block diorite dirt dirt_with_roots
    dripstone_block emerald_block end_bricks end_stone glass gold_block granite grass_block gravel hardened_clay
    ice invisible_bedrock iron_block lapis_block magma moss_block mossy_cobblestone mossy_stone_bricks
    mycelium nether_brick netherite_block netherrack obsidian
    packed_ice pale_moss_block podzol polished_andesite polished_basalt polished_blackstone
    polished_blackstone_bricks polished_deepslate polished_diorite polished_granite polished_tuff prismarine purpur_block
    quartz_block quartz_bricks quartz_pillar raw_copper_block raw_gold_block raw_iron_block red_nether_brick red_poplar_leaves
    red_sand red_sandstone redstone_block reinforced_deepslate sand sandstone sea_lantern smooth_stone snow stone stone_bricks
    stripped_crimson_stem stripped_warped_stem tuff tuff_bricks warped_stem
    barrel blast_furnace crafting_table furnace lit_blast_furnace lit_furnace lit_smoker smithing_table smoker
""".split())
_SOLID_FAMILIES = (
    "_planks", "_log", "_wood", "_hyphae", "_wool", "_concrete", "_concrete_powder",
    "_terracotta", "_stained_glass", "_ore",
)
_COLLISION_FAMILIES = ("_button", "_slab", "_fence", "_fence_gate", "_wall", "_stairs", "_trapdoor")
_COLLISION_BLOCKS = frozenset({
    "air", "anvil", "bed", "brewing_stand", "chipped_anvil", "damaged_anvil", "deprecated_anvil", "fence_gate", "ladder",
    "straw_bed", "trapdoor",
})
_COLLISION_COMPONENT = "minecraft:collision_box"
_TRANSFORMATION = "minecraft:transformation"
_STATE_COMPONENTS = {
    _COLLISION_COMPONENT, _TRANSFORMATION, "minecraft:geometry", "minecraft:material_instances",
    "minecraft:selection_box",
}
_BASE_COMPONENTS = _STATE_COMPONENTS | {
    "minecraft:connection_rule", "minecraft:destructible_by_mining", "minecraft:destruction_particles",
    "minecraft:liquid_detection", "minecraft:precipitation_interactions", "minecraft:replaceable",
}
_DEFINITION_TOKEN = re.compile(r"'(?:\\.|[^'\\])*'|[{}\[\]:,]|-?\d+(?:\.\d+)?[bf]?|[A-Za-z_]\w*")
_STATE_CONDITION = re.compile(r"query\.block_state\('([^']+)'\) == ('[^']+'|-?\d+)")
_BOX_KEYS = tuple(f"{bound}{axis}" for bound in ("min", "max") for axis in "XYZ")
_PANE_CONNECTIONS = tuple(f"minecraft:connection_{direction}" for direction in ("east", "north", "south", "west"))


def _read_definition(text):
    """Read the compound, arrays, strings and numbers in the pinned definitions."""
    tokens = _DEFINITION_TOKEN.findall(text)
    if "".join(tokens) != text:
        raise ValueError("unsupported definition token")
    tokens = iter(tokens)

    def read(token):
        if token == "{":
            values = {}
            key = next(tokens)
            while key != "}":
                key = literal_eval(key) if key.startswith("'") else key
                if key in values or next(tokens) != ":":
                    raise ValueError("invalid definition compound")
                values[key] = read(next(tokens))
                end = next(tokens)
                if end == "}":
                    break
                if end != ",":
                    raise ValueError("invalid compound separator")
                key = next(tokens)
            return values
        if token == "[":
            values = []
            item = next(tokens)
            while item != "]":
                values.append(read(item))
                end = next(tokens)
                if end == "]":
                    break
                if end != ",":
                    raise ValueError("invalid array separator")
                item = next(tokens)
            return values
        if token.startswith("'"):
            return literal_eval(token)
        if token in ("0b", "1b"):
            return token == "1b"
        if token.endswith("f"):
            return float(token[:-1])
        return int(token.removesuffix("b"))

    result = read(next(tokens))
    if next(tokens, None) is not None:
        raise ValueError("trailing definition tokens")
    return result


def _collision_declaration(text):
    definition = _read_definition(text)
    components = definition["components"]
    if _COLLISION_COMPONENT not in components or not components.keys() <= _BASE_COMPONENTS:
        raise ValueError("unsupported base collision components")
    if components.get("minecraft:connection_rule", {}).get("accepts_connections_from") != "none":
        raise ValueError("unsupported collision connection rule")
    conditions = []
    for permutation in definition.get("permutations", []):
        properties = {}
        for term in permutation["condition"].split(" && "):
            match = _STATE_CONDITION.fullmatch(term)
            if match is None:
                raise ValueError("unsupported collision condition")
            key, value = match.groups()
            if key in properties:
                raise ValueError("repeated collision condition property")
            properties[key] = ("string" if value.startswith("'") else "int", literal_eval(value))
        override = permutation["components"]
        if not override.keys() <= _STATE_COMPONENTS:
            raise ValueError("unsupported collision override")
        conditions.append((properties, override))
    return components, conditions


def _declared_boxes(base, conditions, states):
    if any(key not in states or states[key][0] != value[0]
           for properties, _ in conditions for key, value in properties.items()):
        raise ValueError("unknown collision condition property")
    applicable = [override for properties, override in conditions
                  if all(states.get(key) == value for key, value in properties.items())]
    if len(applicable) > 1:
        raise ValueError("overlapping collision conditions")
    components = base | (applicable[0] if applicable else {})
    declaration = components[_COLLISION_COMPONENT]
    if declaration.keys() != {"enabled", "boxes"} or type(declaration["enabled"]) is not bool:
        raise ValueError("unsupported collision box declaration")
    boxes = declaration["boxes"]
    if not isinstance(boxes, list) or declaration["enabled"] != bool(boxes):
        raise ValueError("inconsistent collision box declaration")
    turns = 0
    if _TRANSFORMATION in components:
        transform = components[_TRANSFORMATION]
        turns = transform["RY"]
        identity = dict.fromkeys(("RX", "RXP", "RYP", "RZ", "RZP", "SXP", "SYP", "SZP",
                                 "TX", "TY", "TZ", "hasJsonVersionBeforeValidation"), 0)
        identity.update(SX=1, SY=1, SZ=1, RY=turns)
        if type(turns) is not int or not 0 <= turns <= 3 or transform != identity:
            raise ValueError("unsupported collision transformation")
    resolved = []
    for box in boxes:
        if set(box) != set(_BOX_KEYS) or any(type(box[key]) not in (int, float) for key in _BOX_KEYS):
            raise ValueError("unsupported collision bounds")
        low = [box[key] / 16 for key in _BOX_KEYS[:3]]
        high = [box[key] / 16 for key in _BOX_KEYS[3:]]
        if not all(0 <= lo < hi <= 1 for lo, hi in zip(low, high, strict=True)):
            raise ValueError("collision bounds extend outside the verified unit cell")
        corners = []
        for x, y, z in product(*zip(low, high, strict=True)):
            for _ in range(turns):
                x, z = z, 1 - x
            corners.append((x, y, z))
        axes = tuple(zip(*corners))
        resolved.append(tuple(map(min, axes)) + tuple(map(max, axes)))
    return tuple(resolved)


def _dry_declared_collisions(rows, block_types):
    declarations = {}
    for row in block_types:
        text = row.get("definition", "")
        if isinstance(text, str) and _COLLISION_COMPONENT in text:
            try:
                declarations[row["name"]] = _collision_declaration(text)
            except (AttributeError, KeyError, SyntaxError, StopIteration, TypeError, ValueError):
                continue
    for index, row in enumerate(rows):
        declaration = declarations.get(row["name"])
        if declaration is None:
            continue
        try:
            boxes = _declared_boxes(*declaration, parse_properties(row["states"]))
            exported = tuple(map(tuple, row["collision_shapes"]))
            if len(boxes) == len(exported) and all(
                all(isclose(a, b, rel_tol=0, abs_tol=1e-7) for a, b in zip(box, source, strict=True))
                for box, source in zip(boxes, exported, strict=True)
            ):
                yield index, exported
        except (AttributeError, KeyError, TypeError, ValueError):
            continue


def _dry_pane_collisions(rows):
    # Stock BDS encodes the dry pane's current collision geometry in its four connection bits.
    masks = set(product((("byte", 0), ("byte", 1)), repeat=len(_PANE_CONNECTIONS)))
    for index, row in enumerate(rows):
        if row["name"] != "minecraft:glass_pane":
            continue
        states = parse_properties(row["states"])
        if states.keys() != set(_PANE_CONNECTIONS):
            raise ValueError("unexpected glass pane connection properties")
        mask = tuple(states[key] for key in _PANE_CONNECTIONS)
        if mask not in masks or not row["collision_shapes"]:
            raise ValueError("unexpected glass pane state or collision geometry")
        masks.remove(mask)
        yield index, _exported_collision_shape(row)
    if masks:
        raise ValueError("missing glass pane connection states")


def _dry_builtin_collisions(rows):
    empty = {
        "minecraft:short_grass": {},
        "minecraft:cornflower": {},
        "minecraft:rail": {"rail_direction": ("int", 0)},
    }
    iron_chain = "minecraft:iron_chain"
    leaf_litter = "minecraft:leaf_litter"
    litter_direction = "minecraft:cardinal_direction"
    canopy_leaves = {"minecraft:oak_leaves", "minecraft:cherry_leaves"}
    leaf_flags = ("persistent_bit", "update_bit")
    eligible = empty.keys() | canopy_leaves | {iron_chain, leaf_litter}
    remaining = {(name, None) for name in empty} | {(iron_chain, axis) for axis in "xyz"}
    remaining.update(
        (leaf_litter, (("int", growth), ("string", direction)))
        for growth, direction in product(range(8), ("north", "south", "east", "west"))
    )
    remaining.update(
        (name, flags)
        for name in canopy_leaves
        for flags in product((("byte", 0), ("byte", 1)), repeat=len(leaf_flags))
    )
    for index, row in enumerate(rows):
        name = row["name"]
        if name not in eligible:
            continue
        states = parse_properties(row["states"])
        variant = None
        expected = ()
        if name == iron_chain:
            if states.keys() != {"pillar_axis"} or states["pillar_axis"] not in (
                ("string", "x"), ("string", "y"), ("string", "z"),
            ):
                raise ValueError("unexpected iron chain axis")
            axis = variant = states["pillar_axis"][1]
            expected = (tuple(0 if member == axis else .40625 for member in "xyz")
                        + tuple(1 if member == axis else .59375 for member in "xyz"),)
        elif name == leaf_litter:
            if states.keys() != {"growth", litter_direction}:
                raise ValueError("unexpected leaf litter state properties")
            variant = states["growth"], states[litter_direction]
        elif name in canopy_leaves:
            # Stock BDS reports a full body box in all four states of these two leaves.
            if states.keys() != set(leaf_flags):
                raise ValueError(f"unexpected {name} state properties")
            variant = tuple(states[key] for key in leaf_flags)
            expected = (tuple(_UNIT_COLLISION[0]),)
        elif states != empty[name]:
            if not empty[name]:
                raise ValueError(f"unexpected {name} state")
            continue
        shape = _exported_collision_shape(row)
        if (name, variant) not in remaining or shape != expected:
            raise ValueError(f"unexpected dry collision for {name} {states}")
        remaining.remove((name, variant))
        yield index, shape
    if remaining:
        raise ValueError("missing dry built-in collision states")


def collision_shape(row):
    # An empty or full box at the export's sample position alone cannot identify
    # a static shape. Only the named materials and state-encoded families qualify.
    name = row["name"].removeprefix("minecraft:")
    if name in _SOLID_BLOCKS or name.endswith(_SOLID_FAMILIES):
        if row["collision_shapes"] != _UNIT_COLLISION:
            raise ValueError(f"expected full collision geometry for {row['name']}")
    elif name in _WOOL_CARPETS:
        if row["states"] != "{}" or row["collision_shapes"] != _WOOL_CARPET_COLLISION:
            raise ValueError(f"unexpected wool carpet state or collision geometry for {row['name']}")
    elif name == "waterlily":
        if row["states"] != "{}" or row["collision_shapes"] != [[1 / 16, 0, 1 / 16, 15 / 16, 3 / 32, 15 / 16]]:
            raise ValueError(f"unexpected waterlily state or collision geometry for {row['name']}")
    elif name == "grass_path":
        if row["states"] != "{}" or row["collision_shapes"] != [[0, 0, 0, 1, 0.9375, 1]]:
            raise ValueError(f"unexpected grass path state or collision geometry for {row['name']}")
    elif name == "snow_layer":
        # The thinnest snow has a selection box but no player collision.
        height = parse_properties(row["states"])["height"][1]
        expected = [[0, 0, 0, 1, height / 8, 1]] if height else []
        if row["collision_shapes"] != expected:
            raise ValueError(f"unexpected snow layer collision geometry for {row['states']}")
    elif name == "torch":
        if row["collision_shapes"] != []:
            raise ValueError(f"unexpected torch collision geometry for {row['states']}")
    elif name not in _COLLISION_BLOCKS and not name.endswith(_COLLISION_FAMILIES):
        return None
    return _exported_collision_shape(row)


def _exported_collision_shape(row):
    shape = tuple(tuple(box) for box in row["collision_shapes"])
    if any(len(box) != 6 or not all(isfinite(value) for value in box)
           or not all(box[axis] < box[axis + 3] for axis in range(3)) for box in shape):
        raise ValueError(f"invalid collision box for {row['name']}")
    return shape


def shape_id_rows(shape_ids):
    return ",\n".join(
        "    " + ", ".join(map(str, shape_ids[index:index + 32]))
        for index in range(0, len(shape_ids), 32)
    )


def _sampled_dry_owner_contained(rows, block_types):
    # These builtins have only sampled collision evidence, not declarations.
    # Admit neither touching motion nor support, and never infer a family
    # from plant/material tags or from an empty sample alone.
    leaf_names = {"minecraft:" + name for name in (
            "acacia_leaves azalea_leaves azalea_leaves_flowered birch_leaves cherry_leaves "
            "dark_oak_leaves jungle_leaves mangrove_leaves oak_leaves orange_poplar_leaves "
            "pale_oak_leaves red_poplar_leaves spruce_leaves yellow_poplar_leaves"
    ).split()}
    # PMMP Flower inherits Flowable's empty collision. Only the complete
    # pinned stock classic small-flower family gets this noncontact bound.
    small_flowers = {"minecraft:" + name for name in (
        "allium azure_bluet blue_orchid cornflower dandelion lily_of_the_valley "
        "orange_tulip oxeye_daisy pink_tulip poppy red_tulip white_tulip"
    ).split()}
    if small_flowers != {row["name"] for row in block_types
                          if row["material_type"] == 8 and "fertilize_area" in row["tags"]}:
        raise ValueError("unexpected stock small-flower family")
    # Exact stock singletons physically witnessed outside the protected sweep
    # in the p2225 dry noncontact plant-halo contrasts. Selection offset is not a
    # collision shape or permission for body/support contact.
    dry_plants = {
        "minecraft:brown_mushroom": (1548623150, False, False),
        "minecraft:deadbush": (4209375573, False, True),
        "minecraft:short_dry_grass": (1208577191, True, False),
        "minecraft:tall_dry_grass": (935230755, True, False),
    }
    expected = {
        **{name: {()} for name in dry_plants},
        **{name: {()} for name in small_flowers},
        "minecraft:bush": {()},
        "minecraft:fern": {()},
        **{name: {
            (("persistent_bit", ("byte", persistent)), ("update_bit", ("byte", update)))
            for persistent, update in product(range(2), repeat=2)
        } for name in leaf_names},
        "minecraft:vine": {(("vine_direction_bits", ("int", d)),) for d in range(16)},
        "minecraft:wildflowers": {
            (("growth", ("int", growth)), ("minecraft:cardinal_direction", ("string", direction)))
            for growth, direction in product(range(8), ("north", "south", "east", "west"))
        },
    }
    matches = []
    for index, row in enumerate(rows):
        name = row["name"]
        if name not in expected:
            continue
        state = tuple(sorted(parse_properties(row["states"]).items()))
        # All these stock leaves have a unit collider, never an empty one.
        # This records containment only, not body clearance or support.
        leaf = name in leaf_names
        shape = (tuple(_UNIT_COLLISION[0]),) if leaf else ()
        # Fern and small flowers have position-offset selection bounds.
        # Only their physical collision is relevant to this exterior bound.
        plant = dry_plants.get(name)
        if plant is not None and (row["id"] & 0xFFFFFFFF != plant[0]
                                  or row["water_detection_rule"]["can_contain_liquid"] is not plant[2]
                                  or row["friction"] != .6):
            raise ValueError(f"unexpected dry exterior singleton for {name}")
        offset_selection = (name == "minecraft:fern" or name in small_flowers
                            or plant is not None and plant[1])
        if (state not in expected[name] or row["is_solid"] is not False or row["full_support_faces"] != 0
                or _exported_collision_shape(row) != shape
                or classify(row)[0] != ("position_offset" if offset_selection else "static")
                or offset_selection and row["water_detection_rule"]["can_contain_liquid"] is not False
                or leaf and (row["outline"] != _UNIT_COLLISION[0]
                             or row["visual_shape"] != _UNIT_COLLISION[0]
                             or row["water_detection_rule"]["can_contain_liquid"] is not True)
                or any(not 0 <= v <= 1 for v in row["visual_shape"])
                or not offset_selection and any(not 0 <= v <= 1 for v in row["outline"])):
            raise ValueError(f"unexpected sampled dry exterior state for {name}")
        expected[name].remove(state)
        matches.append(index)
    if any(expected.values()):
        raise ValueError("incomplete sampled dry exterior family")
    return matches


def generate_collision(rows, block_types):
    shapes = {None: 0, (): 1}
    shape_ids = []
    for row in rows:
        shape = collision_shape(row)
        shape_ids.append(shapes.setdefault(shape, len(shapes)))
    dry_shapes = chain(_dry_declared_collisions(rows, block_types), _dry_pane_collisions(rows),
                       _dry_builtin_collisions(rows))
    dry_shape_ids = [[index, shapes.setdefault(shape, len(shapes))]
                     for index, shape in dry_shapes if shape_ids[index] == 0]
    shape_rows = ",\n".join("    " + json.dumps(shape) for shape in shapes)
    return (
        '{\n'
        f'  "source": "EndstoneMC/bedrock-data@{SOURCE_REVISION}",\n'
        '  "notice": "Generated from the MIT-licensed block_palette.json for EndPilot.",\n'
        f'  "shapes": [\n{shape_rows}\n  ],\n'
        f'  "dry_shape_ids": {json.dumps(dry_shape_ids)},\n'
        f'  "dry_owner_contained_ids": {json.dumps(_sampled_dry_owner_contained(rows, block_types))},\n'
        f'  "shape_ids": [\n{shape_id_rows(shape_ids)}\n  ]\n'
        '}\n',
        sum(shape_id != 0 for shape_id in shape_ids) + len(dry_shape_ids), len(shapes) - 1,
    )


def has_position_offset(outline, visual):
    # The export samples shapes at one position. Matching extents with a shift
    # in both horizontal axes can indicate a position-dependent block offset.
    offset = [bound - reference for bound, reference in zip(outline, visual, strict=True)]
    tolerance = 1e-6
    return (
        abs(offset[0]) > tolerance and abs(offset[2]) > tolerance
        and all(abs(offset[axis] - offset[axis + 3]) <= tolerance for axis in range(3))
    )


def classify(row):
    name = row["name"]
    if name == "minecraft:air":
        return "air", _AIR
    if name == "minecraft:unknown":
        return "placeholder", _UNRESOLVED_OVERHANG
    if name.endswith("_door"):
        return "door", _UNRESOLVED
    if name in _DYNAMIC or name.endswith("_shulker_box"):
        return "dynamic", _UNRESOLVED_OVERHANG
    if name in _LIQUIDS:
        return "liquid", _UNRESOLVED
    box = row["outline"]
    if not isinstance(box, list) or len(box) != 6:
        raise ValueError(f"unexpected outline format for {name}")
    if not all(isfinite(value) and -1 <= value <= 2 for value in box):
        raise ValueError(f"outline outside the one-cell neighborhood for {name}")
    if not all(box[axis] < box[axis + 3] for axis in range(3)):
        return "degenerate", _UNRESOLVED
    if has_position_offset(box, row["visual_shape"]):
        return "position_offset", _UNRESOLVED_OVERHANG
    reason = "static_overhang" if any(value < 0 or value > 1 for value in box) else "static"
    return reason, tuple(box)


def generate(rows):
    # Equal boxes share a geometry entry. The export's array order is the runtime ID order.
    boxes = [[], None, None]
    by_box = {}
    shape_ids = []
    classes = defaultdict(Counter)
    for row in rows:
        reason, shape = classify(row)
        classes[reason][row["name"]] += 1
        if isinstance(shape, tuple):
            if shape not in by_box:
                by_box[shape] = len(boxes)
                boxes.append(shape)
            shape = by_box[shape]
        shape_ids.append(shape)
    box_rows = ",\n".join("    " + json.dumps(box) for box in boxes)
    return (
        '{\n'
        f'  "source": "EndstoneMC/bedrock-data@{SOURCE_REVISION}",\n'
        '  "notice": "Generated from the MIT-licensed block_palette.json for EndPilot.",\n'
        f'  "unresolved_overhang_id": {_UNRESOLVED_OVERHANG},\n'
        f'  "boxes": [\n{box_rows}\n  ],\n'
        f'  "shape_ids": [\n{shape_id_rows(shape_ids)}\n  ]\n'
        '}\n',
        {"states": len(shape_ids), "unique_boxes": len(by_box),
         "classes": {reason: {"states": names.total(), "names": dict(sorted(names.items()))}
                     for reason, names in sorted(classes.items())}},
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bedrock_data_checkout", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    rows = load_json(args.bedrock_data_checkout, "block_palette.json")["blocks"]
    block_types = load_json(args.bedrock_data_checkout, "block_types.json")["block_types"]
    outline, report = generate(rows)
    collision, supported, shapes = generate_collision(rows, block_types)
    for filename, expected in (("outline.json", outline), ("collision.json", collision)):
        output = DATA / filename
        if args.check:
            if output.read_text(encoding="utf-8") != expected:
                raise SystemExit(f"{filename} differs from generated data")
        else:
            output.write_bytes(expected.encode("utf-8"))
    if args.report:
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    counts = {reason: group["states"] for reason, group in report["classes"].items()}
    print(f"outline.json: {len(outline)} bytes, {report['unique_boxes']} distinct boxes, {counts}")
    print(f"collision.json: {len(collision)} bytes, {shapes} distinct shapes, {supported} supported states")


if __name__ == "__main__":
    main()
