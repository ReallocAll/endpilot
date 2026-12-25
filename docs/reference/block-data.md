# Bedrock data tables

The SDK bundles its runtime tables by protocol in
[`data/v2225/`](../../src/endpilot/data/v2225) and
[`data/v2193/`](../../src/endpilot/data/v2193). The source distribution also
includes the [generator inputs](../../scripts/data/v2225).

## Look up vanilla block properties

`vanilla_blocks(protocol=2225)` returns a cached read-only mapping of canonical
block names to `VanillaBlock` records. It works before connecting to a server.

```python
from endpilot import vanilla_blocks

ore = vanilla_blocks()["minecraft:iron_ore"]
print(ore.hardness)  # 3.0
copper = ore.tool_properties("minecraft:copper_pickaxe")
print(copper.speed_multiplier, copper.qualifies_for_drops)  # 5.0 True
gold = ore.tool_properties("minecraft:golden_pickaxe")
print(gold.speed_multiplier, gold.qualifies_for_drops)  # 12.0 False
```

`hardness` is the pinned block palette's raw `destroy_speed` value.
`tool_properties()` covers the 48 measured, unenchanted items. Measured
tools with no speed bonus have multiplier `1.0`. A result of `None`
means the item is outside the measured set or the block has no mining rule.
A result with `qualifies_for_drops=None` means that the base speed is known
and drop eligibility is unknown. Eligibility describes whether the tool
satisfies the ordinary drop requirement. Actual drops depend on the block's
loot table and the conditions of the break.

## Regenerate the protocol 2225 block tables

EndstoneMC/bedrock-data at `r26_u6@40570f03ef64e37c71a81388b52fd55da5d73521`
is authoritative for the fields it publishes, including the block palette,
names and shapes. The shared reader checks the SHA-256 of each input file.
[Pinned source](https://github.com/EndstoneMC/bedrock-data/tree/40570f03ef64e37c71a81388b52fd55da5d73521)

`generate_outline_data.py` produces the outline and collision tables. The
collision table takes the ordered `collision_shapes` arrays for its supported
states from `block_palette.json`, including boxes that extend outside a block.
Both block network ID modes use the same palette entries.

Some exact sampled states have a separate dry noncontact exterior bound.
For example, the default brown mushroom has pinned empty collision and
owner-contained visual and outline bounds, with a stock-BDS same-level
noncontact side-halo contrast. This is not a body-contact or footing proof
and does not change either collision-shape table or other mushroom states.

The harvest table packages each state's `light_emission` and `light` values
from `block_palette.json`. It also uses the mining observations included in
the source distribution. The data records tool qualification and survival
crack progress from Windows vanilla Bedrock Dedicated Server `1.26.66.1`,
build `53696234`, and per-state mining speeds from Linux vanilla Bedrock
Dedicated Server `1.26.66.1`, build `53696239`. Both builds use protocol `2225`.
[Packaged mining observations](../../scripts/data/v2225/mining-observations.json)

The same table packages exact block states observed to break in stock
survival. The generator verifies each recorded palette index and network
hash against the pinned palette. The observations cover each recorded
permutation individually and include confirmed breaks that left a different
block such as water in the same cell. [Survival break observations](../../scripts/data/v2225/survival-break-observations.json)

From the source tree or unpacked source distribution, pass a checkout at the
pinned revision to the generators. Python 3.12 or later and the packaged
observations are sufficient to regenerate the tables.

```sh
git clone --branch r26_u6 --single-branch https://github.com/EndstoneMC/bedrock-data.git ../bedrock-data
git -C ../bedrock-data checkout --detach 40570f03ef64e37c71a81388b52fd55da5d73521
python scripts/generate_harvest_data.py ../bedrock-data
python scripts/generate_outline_data.py ../bedrock-data
python scripts/generate_biome_data.py ../bedrock-data
```

Use `--check` on a generator command to compare the output to the
packaged table without rewriting it.

## Regenerate the protocol 2193 block identities

The session lookup table uses a native registry export from stock Windows
BDS 1.26.52.3, build 51798905, with Endstone 0.11.14. Open `/devtools` and
choose **File → Export All** to capture `block_palette.nbt` and
`block_states.json`. The generator verifies the exported identities and the
original 2225 base against their pinned digests. It writes sequential index
ranges for identical states and the remaining 2193 identities. The SDK
resolves those ranges against the bundled 2225 harvest table.
[Endstone DevTools exporter](https://github.com/EndstoneMC/endstone/blob/v0.11.14/src/endstone/core/devtools/vanilla_data.cpp)

From a full EndPilot checkout, extract the original base table from Git. The
Python command preserves the bytes used for the digest. Use the resulting
file with `--base` when running the generator from either the checkout or
an unpacked source distribution.

```sh
python -c "import subprocess; from pathlib import Path; Path('harvest-base.json').write_bytes(subprocess.check_output(['git', 'cat-file', 'blob', '56f3b5ccbabd8ca915d41a6784ea5c1cc21f4ca5']))"
python scripts/generate_block_states.py /path/to/bds/data --base /path/to/harvest-base.json --check
```

Omit `--check` to write the delta to `src/endpilot/data/v2193/block-states.json`.
