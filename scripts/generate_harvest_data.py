"""Generate protocol 2225 block data from the pinned EndstoneMC export."""

import argparse
from itertools import groupby, product
import json
from math import isfinite
from pathlib import Path
import re

from bedrock_source import SOURCE_REVISION, load_json


STATE_VERSION = 18168865
STATE_COUNT = 23960
OUTPUT = Path(__file__).resolve().parents[1] / "src" / "endpilot" / "data" / "harvest-2225.json"
_BREAK_OBSERVATIONS = Path(__file__).with_name("survival-break-observations-2225.json")

# The pinned palette stores block properties as flat SNBT compounds.
_PROPERTY = re.compile(r"(?P<name>'[^'\\]+'|[A-Za-z0-9_]+):(?P<value>'[^'\\]*'|-?[0-9]+b?)(?P<end>[,}])")


def parse_properties(text):
    if text == "{}":
        return {}
    if not text.startswith("{"):
        raise ValueError(f"expected a block state compound: {text!r}")
    properties = {}
    offset = 1
    while True:
        field = _PROPERTY.match(text, offset)
        if field is None:
            raise ValueError(f"invalid property at offset {offset} in {text!r}")
        key = field["name"].strip("'")
        if key in properties:
            raise ValueError(f"repeated property {key!r} in {text!r}")
        token = field["value"]
        if token.startswith("'"):
            value = "string", token[1:-1]
        elif token.endswith("b"):
            number = int(token[:-1])
            if not -128 <= number <= 127:
                raise ValueError(f"invalid byte property {key!r} in {text!r}")
            value = "byte", number
        else:
            number = int(token)
            if not -(2**31) <= number < 2**31:
                raise ValueError(f"invalid int property {key!r} in {text!r}")
            value = "int", number
        properties[key] = value
        offset = field.end()
        if field["end"] == "}":
            if offset != len(text):
                raise ValueError(f"trailing data in {text!r}")
            return properties


def terrain_indices(blocks, block_types):
    unit_cubes = []
    unsafe_support = []
    plain_masonry = []
    friction_overrides = []
    stone_types = {entry["name"] for entry in block_types if "stone" in entry["tags"]}
    full_cell = [0, 0, 0, 1, 1, 1]
    for index, block in enumerate(blocks):
        friction = block["friction"]
        if not isfinite(friction) or friction <= 0:
            raise ValueError(f"invalid ground friction for {block['name']}: {friction}")
        if friction != 0.6:
            friction_overrides.append((index, friction))
        if block["collision_shapes"] != [full_cell]:
            continue
        unit_cubes.append(index)
        name = block["name"]
        # Magma damages players, and piston and shulker collision can change
        # independently of the observed state ID.
        if name in {"minecraft:magma", "minecraft:piston", "minecraft:sticky_piston"} or name.endswith("_shulker_box"):
            unsafe_support.append(index)
        elif name in stone_types and block["states"] == "{}" and block["outline"] == full_cell:
            plain_masonry.append(index)
    return {
        "air": next(i for i, block in enumerate(blocks) if block["name"] == "minecraft:air"),
        "unknown": next(i for i, block in enumerate(blocks) if block["name"] == "minecraft:unknown"),
        "unit_cubes": unit_cubes,
        "unsafe_support": unsafe_support,
        "plain_masonry": plain_masonry,
        "friction_overrides": friction_overrides,
    }


def bed_states(blocks, states):
    directions = ("south", "west", "north", "east")
    beds = []
    for index, (block, properties) in enumerate(zip(blocks, states, strict=True)):
        name = block["name"]
        if name == "minecraft:bed":
            facing = directions[properties["direction"][1]]
        elif name == "minecraft:straw_bed":
            facing = properties["minecraft:cardinal_direction"][1]
        else:
            continue
        beds.append((index, name, facing, bool(properties["head_piece_bit"][1]),
                     bool(properties["occupied_bit"][1])))
    return beds


def state_lookup(states, names):
    layouts = {}
    layout_ids = []
    first = 0
    for last, name in names:
        rows = states[first:last + 1]
        fields = rows[0].keys()
        if any(row.keys() != fields for row in rows):
            raise ValueError(f"inconsistent block state keys for {name}")

        columns = []
        for key in fields:
            kind = rows[0][key][0]
            column = [row[key] for row in rows]
            if any(prop[0] != kind for prop in column):
                raise ValueError(f"inconsistent block state type for {name}[{key}]")
            values = [prop[1] for prop in column]
            first_change = next((i for i, value in enumerate(values) if value != values[0]), len(rows))
            columns.append((first_change, key, kind, tuple(dict.fromkeys(values))))

        # The first property change identifies its stride in the original palette.
        layout = tuple((key, kind, values) for _, key, kind, values in sorted(columns, key=lambda row: (-row[0], row[1])))
        expanded = [
            {key: (kind, value) for (key, kind, _), value in zip(layout, values, strict=True)}
            for values in product(*(values for _, _, values in layout))
        ]
        if expanded != rows:
            raise ValueError(f"block state layout does not reproduce the palette for {name}")
        layout_ids.append(layouts.setdefault(layout, len(layouts)))
        first = last + 1
    return {"version": STATE_VERSION, "layouts": list(layouts), "layout_ids": layout_ids}


def light_runs(blocks, field):
    values = [block.get(field) for block in blocks]
    if any(type(value) is not int or not 0 <= value <= 15 for value in values):
        raise ValueError(f"expected {field} between 0 and 15 for every palette state")
    runs = []
    last = -1
    for value, group in groupby(values):
        last += sum(1 for _ in group)
        runs.append((last, value))
    return runs


def palette_metadata(blocks, block_types):
    """Build the state table sections independently of mining observations."""
    if len(blocks) != STATE_COUNT:
        raise ValueError(f"expected {STATE_COUNT} states in the protocol 2225 palette")
    if any(type(row["version"]) is not int or row["version"] != STATE_VERSION for row in blocks):
        raise ValueError(f"expected block state version {STATE_VERSION}")

    hashes = [block["id"] & 0xffffffff for block in blocks]
    if len(set(hashes)) != len(hashes):
        raise ValueError("duplicate network block hashes")

    names = []
    last = -1
    for name, rows in groupby(blocks, key=lambda row: row["name"]):
        last += sum(1 for _ in rows)
        names.append((last, name))
    declared = {entry["name"] for entry in block_types}
    palette_names = {name for _, name in names}
    if len(palette_names) != len(names) or len(declared) != len(block_types) or declared != palette_names:
        raise ValueError("block types and contiguous state name ranges disagree")

    states = [parse_properties(block["states"]) for block in blocks]
    return hashes, {
        "terrain": terrain_indices(blocks, block_types),
        "bed_states": bed_states(blocks, states),
        "block_names": names,
        "state_lookup": state_lookup(states, names),
        "light_emission": light_runs(blocks, "light_emission"),
        "light_filter": light_runs(blocks, "light"),
    }


def encode_rules(names, mining):
    if mining.keys() != {name for _, name in names}:
        raise ValueError("mining rules and the pinned palette disagree on block names")
    rules = [None]
    rule_ids = {}
    block_ids = {}
    for _, name in names:
        rule = mining[name]
        if rule is None:
            block_ids[name] = 0
            continue
        required, speeds = rule
        required_names = None if required is None else tuple(sorted(required))
        speed_items = tuple(sorted(speeds.items()))
        key = required_names, speed_items
        if key not in rule_ids:
            rule_ids[key] = len(rules)
            rules.append((required_names, dict(speed_items)))
        block_ids[name] = rule_ids[key]
    return rules, block_ids


def block_catalog_metadata(blocks, names, qualification):
    hardness = {}
    for block in blocks:
        name, value = block["name"], block["destroy_speed"]
        if type(value) not in (int, float) or not isfinite(value):
            raise ValueError(f"invalid hardness for {name}: {value!r}")
        if hardness.setdefault(name, value) != value:
            raise ValueError(f"block catalog needs per-state hardness for {name}")
    by_block = qualification["by_block"]
    return {
        "hardness_source": f"EndstoneMC/bedrock-data@{SOURCE_REVISION}:block_palette.json:destroy_speed",
        "hardness": [hardness[name] for _, name in names],
        # The named qualification tools were also measured in the native speed capture.
        "tools": qualification["tools"][1:],
        "unknown_qualification": [name for _, name in names if by_block[name][0] == "A"],
    }


def observed_survival_breaks(blocks, hashes):
    from bedrock_mining import _NON_HARVESTABLE

    observations = json.loads(_BREAK_OBSERVATIONS.read_bytes())
    if (observations["schema"] != 1 or observations["protocol"] != 2225
            or observations["bedrock_data_revision"] != SOURCE_REVISION
            or observations["stock_bds"] != {"version": "1.26.66.1", "build": 53696234}):
        raise ValueError("survival breaks are for a different observation schema or block palette")
    indices = set()
    for index, network_hash, name in observations["states"]:
        if (type(index) is not int or not 0 <= index < len(blocks) or index in indices
                or type(network_hash) is not int or network_hash != hashes[index]
                or name != blocks[index]["name"] or name in _NON_HARVESTABLE
                or blocks[index]["destroy_speed"] < 0):
            raise ValueError(f"invalid or duplicate observed survival break: {(index, network_hash, name)!r}")
        indices.add(index)
    return sorted(indices)


def generate(source: Path) -> str:
    from bedrock_mining import build_rules, mining_observations

    document = load_json(source, "block_palette.json")
    if document["type"] != "hashed":
        raise ValueError("expected a palette with vanilla network hashes")
    blocks = document["blocks"]
    block_types = load_json(source, "block_types.json")["block_types"]
    items = load_json(source, "items.json")["items"]

    hashes, metadata = palette_metadata(blocks, block_types)
    names = metadata["block_names"]
    qualification, speeds = mining_observations()
    mining = build_rules(block_types, items, blocks, qualification=qualification, speeds=speeds)
    rules, block_ids = encode_rules(names, mining)
    palette = [(network_hash, block_ids[block["name"]]) for block, network_hash in zip(blocks, hashes, strict=True)]

    def compact(value):
        return json.dumps(value, separators=(",", ":"), sort_keys=True)

    rule_rows = ",\n".join("    " + compact(rule) for rule in rules)
    name_rows = ",\n".join("    " + compact(names[i:i + 8])[1:-1] for i in range(0, len(names), 8))
    state_rows = ",\n".join("    " + compact(palette[i:i + 32])[1:-1] for i in range(0, len(palette), 32))
    terrain = compact(metadata["terrain"])
    beds = compact(metadata["bed_states"])
    lookup = compact(metadata["state_lookup"])
    light_emission = compact(metadata["light_emission"])
    light_filter = compact(metadata["light_filter"])
    catalog = compact(block_catalog_metadata(blocks, names, qualification))
    survival_breaks = compact(observed_survival_breaks(blocks, hashes))
    return (
        f'{{\n  "terrain": {terrain},\n  "bed_states": {beds},\n  "rules": [\n{rule_rows}\n  ],\n'
        f'  "block_names": [\n{name_rows}\n  ],\n  "palette": [\n{state_rows}\n  ],\n'
        f'  "state_lookup": {lookup},\n  "light_emission": {light_emission},\n  "light_filter": {light_filter},\n'
        f'  "block_catalog": {catalog},\n'
        f'  "observed_survival_breaks": {survival_breaks}\n}}\n'
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bedrock_data", type=Path, help="directory containing the pinned bedrock-data JSON files")
    parser.add_argument("--check", action="store_true", help="check existing tables without writing")
    args = parser.parse_args()
    payload = generate(args.bedrock_data)
    if args.check:
        if OUTPUT.read_text(encoding="utf-8") != payload:
            raise SystemExit(f"{OUTPUT.name} differs from generated data")
    else:
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_bytes(payload.encode("utf-8"))
    print(f"{OUTPUT.name}: {len(payload.encode('utf-8'))} bytes from {SOURCE_REVISION}")


if __name__ == "__main__":
    main()
