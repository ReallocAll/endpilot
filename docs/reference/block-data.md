# Bedrock data tables

The SDK bundles [runtime tables by protocol](../../src/endpilot/data).
Use the negotiated `client.protocol.number` for offline lookups. The default
of the standalone catalog functions remains 2225.

## Historical hashed registries

[The generator](../../scripts/generate_block_families.py) pins 15 stable
[EndstoneMC/bedrock-data](https://github.com/EndstoneMC/bedrock-data)
commits and Git trees. For each input it checks the game build, palette type,
tree and base digests. It stores changed and removed block rows, additional
shapes, item IDs, stack limits, armor values and recipe-tag differences against
the packaged 2259 export. A removed block stays unknown. A table row number
has no meaning as a network ID.

Run `python scripts/generate_block_families.py --check /path/to/export`
with one or more clean source trees listed in `SOURCES`. Omit `--check`
to regenerate those versions. The [coverage table](compatibility.md)
identifies shared registries. At login a stock checksum and matching block
declarations are required. For these historical exports the SDK also checks
the complete set of item names before resolving name-based recipe tags.
Numeric lookups require the matching ID map. Protocol 2225 retains its
existing block tables and uses only the generated item delta. A custom pack,
experimental feature or unknown item mapping can leave a recipe unresolved.

## Plant selection on older worlds

On 776 and 786 the placement of short grass, fern and dandelion depends
on all three coordinates. The SDK translates the exported UI box at the
observed position. A 776 dandelion is narrower than a 786 dandelion.
From 800 onward the current offset rule is used for matching states.
The origin outline in the export already includes an offset. Treating
that outline as fixed can obscure a reachable block beside the plant.
A missing or wet extra layer prevents this dry-plant inference.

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

## Protocol 2193 sequential block identities

The family generator reconstructs the verified 1.26.52.3 order by sorting
blocks by unsigned `name_hash` and preserving each block’s permutation
order. It checks the digest of all 22,091 network hashes in sequence.
Only the index translation uses ranges shared with 2225. Names and
properties come from the 2193 registry. Other hashed exports do not
implicitly gain sequential ID support.

## Protocol 2259 vanilla registry

The 2259 hashed identity registry is generated from
[EndstoneMC/bedrock-data, r26_u7](https://github.com/EndstoneMC/bedrock-data/tree/6a4ae4634be8e2b4e9f3889f6b7cc9dc30175855)
for Bedrock Dedicated Server 1.26.71.1, with block-state serialization
version 18168865. The upstream export identifies network hashes; its
generated internal row order is **not** a native runtime palette index.
Pass `protocol=2259` and `hashed=True` to offline block state lookup.
Unhashed lookup is unavailable for this export.

The generated registry has 1,507 block names and 25,047 unique hashed
states, 2,109 item stack capacities and 90 biome definitions. Item
recipe-tag and entity identity data uses the same pinned upstream export.
Runtime terrain interpretation is tied to the observed matching hashed
vanilla StartGame registry, not just the reported game version. Geometry
and previously measured mining rules are retained only when their exact
typed state and corresponding static comparison qualify. New or changed
states are identifiable without claiming measured movement, collision
support or mining behavior; special older dry traversal calibrations are
not silently transferred. Ordinary static geometry does not require a
new collision measurement when the existing exact state already proves
the ordinary stance and the pinned current shape agrees: the 14 vanilla
leaf families have full-cube bodies and dry support, and known state-free
non-liquid-containing ordinary flowers, fungi and ground plants with
explicitly empty current collision remain clear in the dry layer.
These checks require matching typed states and hashes, ordinary friction,
known prior terrain classification and an observed auxiliary layer.

For the 32 wildflower growth and direction combinations, the 2259
registry records an empty collision body and an unchanged selection
outline for each exact state. Walking and dry steps require known support
and an observed empty auxiliary layer. The flowers remain selectable.
This check is specific to wildflowers. Other thin covers, including
pink petals, require their own evidence. Some plants have world-position
dependent outlines. Their unresolved selection remains separate.
Live server action results remain the evidence for success.

Reproduce the data with `python scripts/generate_registry_2259.py
/path/to/bedrock-data-checkout --check` (omit `--check` to write). The
generator verifies the exact upstream Git tree and comparison base
digests; the generated manifest records source and output digests.

Attribution: Bedrock Data by EndstoneMC, generated from Minecraft Bedrock
Dedicated Server with bedrock-dumper, licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Not an official
Minecraft product. Not approved by or associated with Mojang or Microsoft.
