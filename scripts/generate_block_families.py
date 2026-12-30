"""Generate hashed block and item differences from pinned EndstoneMC/bedrock-data exports.

Identical blocks share the 2259 rows. Shape IDs index the same immutable prefix
followed by family-specific shapes. No row ordinal is a runtime network ID.
"""
import argparse
import json
from hashlib import sha256
from pathlib import Path

from generate_registry_2259 import OUTPUT, OLD_DIGESTS, VERSION, encode, git_tree, read_old, registry, rows

# Network protocol, BDS build, upstream commit and Git tree.
SOURCES = {
    776: ("1.21.62.01", "8e385827a85d5e7c9c06bf0d01dba83990f304bb",
           "6fe02bfd28a7049264b60de7f2a0119093e904ae"),
    786: ("1.21.73.01", "a1c7870dd01857954408be251c6da4b84f9cfd82",
           "a02401a8e2bacdc09cde9119c72e11b56722bca6"),
    800: ("1.21.84.1", "c51e73bd2558fad89ef5213342122de9dbf39360",
           "47dffe156e58d3419607394d33617294b9646298"),
    819: ("1.21.95.1", "fca47249ea9e1d260f5e1a705f9e30e333c6aaa3",
           "b93cb3904d8d70f208033f3d72cbacb420950c64"),
    827: ("1.21.102.1", "e173e2716baa831c210c27cffb57d3a91b484969",
           "239d4047211b9d0a237e8ecf552888f2382c5250"),
    844: ("1.21.114.1", "ff6fab4afbcfaa40b27d4fd79746d11353a0abac",
           "5ba227bf9d5e239edec4eda4f42b08659233094d"),
    860: ("1.21.124.2", "aec72e6df13812516ef558c142a44ada7c4268ab",
           "fd8431d516e129029d8e0b7c7b25d5a4990c4230"),
    898: ("1.21.132.3", "a1515b59bc8d325fa0efdf5c160f20a338af4b67",
           "78e2cc1bb7b5a2ff29ff8fad975b15f97fc3ad80"),
    924: ("1.26.3.1", "43afd992650f4b5af24a51773441224ce2a2c129",
           "69cf1d4413c05daeeb04ec33a63ae25703f6e539"),
    944: ("1.26.14.1", "1ee581835d7805088e8d271a644c5e67bf141e7f",
           "774c25b38799407134e41d8378ea8f8f74de14e1"),
    975: ("1.26.23.1", "16d8296ed300f74f46dcfa60c41605fc84e01641",
           "54e25b22f0c1201a3961108c588cd17f2f3bc4d7"),
    1001: ("1.26.36.1", "f7b6982a1228dd2b555f0b6cd96a736c6d3b8d05",
           "beb3179c5e908366ed95d11fe1b106594a2da434"),
    2169: ("1.26.45.1", "93ac0b6e337af2e54225df58f5ef27558621c522",
           "aca6a30c6e6a7ef118be961e8f0d5c61cd2de492"),
    2193: ("1.26.52.3", "0e1f2d58c56d51d26fdb4bb85e23c9488f07ce81",
           "3e5ddc0bec5baf2bc74993c484e0cd0bca081b24"),
    2225: ("1.26.66.1", "5afabb430560c23adc97dd7f6cbf5a89bce92339",
           "31782beb0f7b935c426620b0deb8d25f6674bfea"),
}


def block_rows(files):
    return {row[0]: row for name, data in files.items() if name.startswith("blocks-")
            for row in json.loads(data)}


def item_delta(root, files, provenance):
    base_items = {row[0]: row for row in json.loads(files["items.json"])}
    base_tags = json.loads(files["recipe-tags.json"])
    items = {}
    ids = set()
    tags = {}
    for item in rows(root, "items", "item"):
        name, item_id, capacity, armor = (item[field] for field in (
            "identifier", "id", "max_stack_size", "armor_value",
        ))
        if (not isinstance(name, str) or not name.startswith("minecraft:") or name in items
                or type(item_id) is not int or not -(1 << 15) <= item_id < (1 << 15) or item_id in ids
                or type(capacity) is not int or capacity <= 0 or type(armor) is not int or armor < 0):
            raise ValueError(f"duplicate or invalid item metadata: {name}")
        items[name] = [name, item_id, capacity, armor]
        ids.add(item_id)
        item_tags = item["tags"]
        if (type(item_tags) is not list or any(type(tag) is not str or not tag for tag in item_tags)
                or len(set(item_tags)) != len(item_tags)):
            raise ValueError(f"invalid recipe tags: {name}")
        for tag in item_tags:
            tags.setdefault(tag, []).append(name)
    tags = {tag: sorted(members) for tag, members in sorted(tags.items())}
    if not items or not tags:
        raise ValueError("empty upstream item or recipe tag registry")
    return {
        **provenance,
        "counts": {"items": len(items), "tags": len(tags)},
        "removed": sorted(base_items.keys() - items.keys()),
        "items": [row for name, row in sorted(items.items()) if base_items.get(name) != row],
        "removed_tags": sorted(base_tags.keys() - tags.keys()),
        "tags": {tag: members for tag, members in tags.items() if base_tags.get(tag) != members},
    }


def validate_offset_plants(root, files):
    base = block_rows(files)
    shapes = json.loads(files["shapes.json"])
    grasses = ("short_grass", "fern")
    flowers = (
        "allium azure_bluet blue_orchid cornflower dandelion lily_of_the_valley "
        "orange_tulip oxeye_daisy pink_tulip poppy red_tulip torchflower white_tulip"
    ).split()
    for name in (*grasses, *flowers):
        ui = [0.1, 0, 0.1, 0.9, 0.8, 0.9] if name in grasses else [0.15, 0, 0.15, 0.7, 0.6, 0.7]
        block = json.loads((root / "blocks" / f"{name}.json").read_bytes())["block"]
        _, layout, (row,) = base[f"minecraft:{name}"]
        part, = block["permutations"]
        if (layout or block["states"] or part["states"] or (part["network_id"] & 0xffffffff) != row[0]
                or block["collision_shapes"] or block["ui_shape"] != ui
                or block["outline"] != shapes["outline"][row[4]]):
            raise ValueError(f"unexpected plant geometry for {name}")


def sequential_2193(root, old):
    """Rebuild the verified 1.26.52 order from unsigned name hashes and permutations."""
    blocks = sorted(rows(root, "blocks", "block"), key=lambda block: int(block["name_hash"], 16))
    hashes = [part["network_id"] & 0xffffffff for block in blocks for part in block["permutations"]]
    digest = sha256(b"".join(value.to_bytes(4, "little") for value in hashes)).hexdigest()
    if digest != "e2bb07ac5c37f42ddc8e9b649f99ecb3620774487c21538f0b6da5b46670954c":
        raise ValueError("2193 sequential palette order changed")
    positions = {value: i for i, (value, _) in enumerate(old["harvest.json"]["palette"])}
    ranges, exceptions = [], []
    for dest, value in enumerate(hashes):
        src = positions.get(value)
        if src is None:
            exceptions.append([dest, value])
        elif ranges and ranges[-1][0] + ranges[-1][2] == dest and ranges[-1][1] + ranges[-1][2] == src:
            ranges[-1][2] += 1
        else:
            ranges.append([dest, src, 1])
    return {"ranges": ranges, "exceptions": exceptions}


def generate(root):
    manifest = json.loads((root / "manifest.json").read_bytes())
    number = manifest["game"]["protocol"]
    build, revision, tree = SOURCES[number]
    if git_tree(root).hex() != tree or manifest["game"] != {
        "version": build, "channel": "stable", "protocol": number,
    } or manifest["palette"] != {"type": "hashed", "block_state_version": VERSION}:
        raise ValueError("unexpected upstream build or Git tree")
    base = json.loads((OUTPUT / "manifest.json").read_bytes())
    files = {}
    for name, digest in base["sha256"].items():
        if name.startswith("blocks-") or name in ("shapes.json", "items.json", "recipe-tags.json"):
            data = (OUTPUT / name).read_bytes()
            if sha256(data).hexdigest() != digest:
                raise ValueError(f"changed base registry: {name}")
            files[name] = data
    provenance = {
        "source": f"EndstoneMC/bedrock-data@{revision}", "source_tree": tree,
        "upstream": manifest, "license_text": (root / "LICENSE").read_text(encoding="utf-8"),
        "base_tree": base["source_tree"],
    }
    items = encode(item_delta(root, files, provenance))
    if number == 2225:
        # The existing 2225 palette includes sequential IDs and calibrated shapes.
        validate_offset_plants(root, files)
        return number, {"item-delta.json": items}
    shapes = json.loads(files["shapes.json"])
    old_tables = read_old()
    generated, counts = registry(root, manifest, old_tables, base_shapes=shapes)
    new_shapes = json.loads(generated["shapes.json"])
    old, new = block_rows(files), block_rows(generated)
    delta = {
        **provenance, "old_source_digests": OLD_DIGESTS, "counts": counts,
        "removed": sorted(old.keys() - new.keys()),
        "blocks": [row for name, row in sorted(new.items()) if old.get(name) != row],
        "shapes": {key: new_shapes[key][len(prefix):] for key, prefix in shapes.items()},
    }
    if number in (776, 786):
        # UI bounds are unshifted. The exported outline already includes
        # the position-specific offset at the origin.
        delta["plant_boxes"] = {
            block["identifier"]: block["ui_shape"] for block in rows(root, "blocks", "block")
            if block["identifier"] in ("minecraft:short_grass", "minecraft:fern", "minecraft:dandelion")
        }
    if number == 2193:
        delta["sequential"] = sequential_2193(root, old_tables)
    return number, {
        "hashed-blocks.json": encode(delta),
        "item-delta.json": items,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path, nargs="+")
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args()
    for root in options.sources:
        protocol, outputs = generate(root)
        for name, raw in outputs.items():
            target = OUTPUT.parent / f"v{protocol}" / name
            if options.check:
                if target.read_bytes() != raw:
                    raise SystemExit(f"registry output differs: {target}")
            else:
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(raw)
            print(protocol, name, len(raw), json.loads(raw)["counts"], flush=True)


if __name__ == "__main__":
    main()
