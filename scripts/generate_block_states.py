"""Generate protocol 2193 block identities from the native BDS registry export."""

import argparse
import gzip
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from struct import Struct


DATA = Path(__file__).resolve().parents[1] / "src/endpilot/data"
BASE = DATA / "v2225/harvest.json"
OUTPUT = DATA / "v2193/block-states.json"
BASE_SHA256 = "8ebeb4102cfdfc4c840d8a56ca3f995874994eb8a3e674512ec0262a787ab76e"
NATIVE_SHA256 = "d776f1374b5a5693c04a5c362ef8b9eb46f60a138dfd62e226bb85d29ae176a8"


class PaletteNBT:
    """Read the big-endian DevTools palette tags."""

    def __init__(self, payload):
        self.payload = payload
        self.offset = 0

    def read(self, format):
        field = Struct(">" + format)
        value, = field.unpack_from(self.payload, self.offset)
        self.offset += field.size
        return value

    def string(self):
        length = self.read("H")
        start = self.offset
        self.offset += length
        return self.payload[start:self.offset].decode("utf-8")

    def compound(self):
        fields = {}
        while kind := self.read("B"):
            name = self.string()
            if name in fields:
                raise ValueError(f"duplicate NBT field {name!r}")
            fields[name] = self.value(kind)
        return fields

    def value(self, kind):
        if kind == 1:
            return "byte", self.read("b")
        if kind == 3:
            return "int", self.read("i")
        if kind == 8:
            return "string", self.string()
        if kind == 9:
            element = self.read("B")
            count = self.read("i")
            if count < 0:
                raise ValueError(f"negative NBT list count {count}")
            return "list", [self.value(element) for _ in range(count)]
        if kind == 10:
            return "compound", self.compound()
        raise ValueError(f"unsupported NBT tag {kind}")

    def read_states(self):
        if self.read("B") != 10 or self.string():
            raise ValueError("expected an unnamed root NBT compound")
        root = self.compound()
        if set(root) != {"blocks"} or self.offset != len(self.payload):
            raise ValueError("expected only the native block palette")
        list_type, rows = root["blocks"]
        if list_type != "list":
            raise ValueError("expected the native block palette list")
        for row_type, row in rows:
            if row_type != "compound" or set(row) != {"name", "states", "version"}:
                raise ValueError("unexpected block state structure")
            name_type, name = row["name"]
            props_type, props = row["states"]
            version_type, version = row["version"]
            if (name_type, props_type, version_type) != ("string", "compound", "int"):
                raise ValueError(f"unexpected block state tags for {name!r}")
            yield name, tuple(sorted(props.items())), version


def read_native(export):
    palette = gzip.decompress((export / "block_palette.nbt").read_bytes())
    hashed_export = export / "block_states.json.gz"
    if hashed_export.is_file():
        hashes = json.loads(gzip.decompress(hashed_export.read_bytes()))
    else:
        hashes = json.loads((export / "block_states.json").read_bytes())
    for (name, props, version), hash_row in zip(PaletteNBT(palette).read_states(), hashes, strict=True):
        native_hash = hash_row["blockStateHash"] & 0xFFFFFFFF
        if name != hash_row["name"]:
            raise ValueError(f"native hash and serialization ID disagree for {name}, {props}")
        yield name, props, version, native_hash


def read_base(payload: bytes):
    table = json.loads(payload)
    layout_tables = table["state_lookup"]
    first = 0
    for (last, name), layout_index in zip(table["block_names"], layout_tables["layout_ids"], strict=True):
        layout = layout_tables["layouts"][layout_index]
        fields = [tuple((key, (value_type, value)) for value in values) for key, value_type, values in layout]
        rows = product(*fields)
        for index, props in zip(range(first, last + 1), rows, strict=True):
            yield name, tuple(sorted(props)), layout_tables["version"], table["palette"][index][0]
        first = last + 1


def create_delta(native, base):
    indices = {state: index for index, state in enumerate(base)}
    ranges = []
    changed = []
    for index, state in enumerate(native):
        base_index = indices.get(state)
        if base_index is None:
            changed.append((index, state))
            continue
        if ranges and index == ranges[-1][0] + ranges[-1][2] and base_index == ranges[-1][1] + ranges[-1][2]:
            ranges[-1][2] += 1
        else:
            ranges.append([index, base_index, 1])
    return {"count": len(native), "ranges": ranges, "states": changed}


def generate(export: Path, *, base: Path = BASE) -> bytes:
    native = tuple(read_native(export))
    digest = sha256(json.dumps(native, separators=(",", ":")).encode()).hexdigest()
    if digest != NATIVE_SHA256:
        raise ValueError(f"unexpected native palette identity digest {digest}")
    base_payload = base.read_bytes()
    base_digest = sha256(base_payload).hexdigest()
    if base_digest != BASE_SHA256:
        raise ValueError(
            f"unexpected protocol 2225 base digest {base_digest}; "
            f"pass the original table via --base (expected {BASE_SHA256})"
        )
    data = create_delta(native, tuple(read_base(base_payload)))
    data["native_sha256"] = digest
    data["base_sha256"] = base_digest
    return (json.dumps(data, separators=(",", ":")) + "\n").encode()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("--base", type=Path, default=BASE, help="original protocol 2225 harvest table")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    expected = generate(args.export, base=args.base)
    if args.check:
        if OUTPUT.read_bytes() != expected:
            raise SystemExit(f"{OUTPUT.name} differs from generated data")
    else:
        OUTPUT.write_bytes(expected)
    print(f"{OUTPUT.name}: {len(expected)} bytes")


if __name__ == "__main__":
    main()
