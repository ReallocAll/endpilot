# Mining and gathering

## Find a vein or mine from your current position

`bot.find_block_vein(position, max_blocks=100, max_distance=16, flood_radius=1)`
starts at an observed block and returns connected primary-layer blocks of
the same vanilla name, in breadth-first order. Read `.matches` for the block
positions and `.complete` to see whether the bounded search could account
for every reachable match. Unknown observations and truncation can make it
incomplete. The cache query sends no packets. Pass the positions to
`collect_targets()` to attempt the matches in that order.

`bot.can_mine_block(position)` checks the last observed primary layer in the
current dimension for the local player. The synchronous query sends no packets
and preserves the current aim and held mining target.

In survival on the verified vanilla protocol 2225 palette, the check is
independent of the held tool.

- `True` means the exact vanilla block state has recorded survival break
  evidence and can be targeted by the encoded aim used by
  `mine_block(position, face=None)`.
- `False` means the verified target is air, ordinary water or lava, has
  negative palette hardness, or is geometrically excluded by reach or occlusion
  from the current pose.
- `None` covers a missing observation, unverified palette, unsupported block,
  or an aim that a finite sample cannot confirm.

Survival coverage includes diamond ore, glass, cobblestone and the observed
vertical oak log state. An unobserved permutation of a supported block name
yields `None` unless it has a separately verified exclusion.

Creative coverage uses the verified vanilla protocol 2225 palette. For a
non-air target, it requires confirmed permission to mine (`MINE`), a confirmed
main hand, and a server-observed dry, stationary standing pose with flight
inactive. Both block layers must be clear throughout the observed player body.
The target must be hittable within the current 4.5-block automatic aim range.

- `True` covers the plain dirt and obsidian states with an empty main hand.
- `False` covers confirmed air, or plain dirt with a diamond sword under the
  conditions above.
- `None` covers unsupported blocks and held items, missing observations, and
  unconfirmed aim, including non-air targets beyond the automatic aim range.

Other game modes and ended sessions yield `None`. Use `mining_face(position)`
for geometric status. The server decides whether the attempt completes and
produces drops.

`bot.estimate_mining_ticks(position)` returns the nominal break ticks for the
confirmed main-hand stack or bare hand. It reads the current dimension's
observed primary block without sending packets, changing the aim, or changing
the held mining target. The query uses exact states observed to break in
vanilla protocol 2225 and a stationary, grounded survival stance. In dry
conditions it supports unenchanted tools from the measured catalog and
applicable Efficiency I–V, with no observed status effects or only Haste I.
In those dry conditions, a tool with Efficiency I–V can also have
Unbreaking I–III, which affects only durability.
With a confirmed unenchanted tool that qualifies for drops, dry estimates
also support Haste II–III, Mining Fatigue I–III, and Haste I–III combined
with Mining Fatigue I–III. In these cases each active effect needs a current
add or update report for the local player. When its reported duration elapses
from local receipt, the estimate returns `None` until a supporting update or
removal is observed.
Missing observations, unsupported equipment or effects, and unknown harvest
eligibility yield `None`.
Scripts started with `python_repl` can call the same query on the resident
bot and receive a tick count or `None`.
After the server reports nonzero motion for the local player, estimates resume with
a fresh grounded correction that reports zero movement and matches the
current observed position.

The estimate divides hardness times 30 by effective speed when the tool
qualifies and uses 100 when it can break the block without qualifying. For
verified levels `h` and `f`, Haste multiplies speed by `(1 + 0.2 × h) × 1.2^h`
and Mining Fatigue multiplies it by `0.21^f`. Haste I alone multiplies the
effective speed by 1.44 after applicable Efficiency bonuses. When both effects
are present their factors multiply. The query assumes the current
conditions persist and rounds up to at least one tick after applying the
speed factors. An iron axe on the verified oak log state takes 10 nominal
ticks without effects and 7 under Haste I. Use `can_mine_block` for reach
and aim. Server completion events and network elapsed time are separate
observations.

In fully submerged conditions, the query requires a verified vanilla hashed
palette, an observed still pool of source water around the feet and head, an
unenchanted tool that qualifies for drops, and a confirmed empty head slot or
iron helmet. The head slot needs a current server description and no
unsettled equipment request.
The pool must include adjacent cells and the layer above the head, with known
support beneath the feet. An empty head slot or a plain iron helmet divides
speed by five. An iron helmet with only Aqua Affinity I uses the dry speed.
Haste and Mining Fatigue I–III, alone or together, apply the same speed
factors as on land. Each active effect, including Haste I alone, needs a
current local add or update report.
The query combines all factors before rounding and returns `None` when the
submerged effect result would encode zero progress per tick. For example, an
iron shovel on ordinary dirt with Haste II takes two nominal ticks in dry
conditions or with Aqua Affinity I, and seven ticks in source water with an
empty head slot or plain iron helmet.

`await bot.mine_block(position, face=None)` selects an observed reachable
face and aims without moving. It raises `MiningFaceUnavailable` before
starting the break if no face can be confirmed. Omit `face` to use the
default top face (`1`), or pass the face explicitly. A completed action
returns the observed `BlockUpdate`.

On protocol 2225 with the verified vanilla hashed palette,
`await bot.mine_block(position, allow_source_water=True)` can also return a
main-layer source-water update at the target after its own START. This applies
to observed kelp (`kelp_age=0`), ice, frosted ice (`age=0`), a live sea pickle
(`cluster_count=0`, `dead_bit=0`), and seagrass (`sea_grass_type=default`).
If the original state changes or becomes unobserved before START, the call
raises `MiningFaceUnavailable` for automatic face selection or `ValueError`
for an explicit face. An intervening change to another state disqualifies
a later source-water receipt. The receipt certifies the observed state transition.
It can come from any player or world action and requires no pickup.
Completed mining events still require main-layer air.
Other hashed states use the usual air receipt. Unsupported protocol versions
and block palettes raise `ValueError` before any mining input for this option.

`await bot.mine_block(position, replace_current=True)` can take over an active
whole-block mining call. The new call first checks the observed non-air target,
its reach and face, and whether the player can send input. It waits for the
old hold to release, then rechecks the target before starting ahead of queued
mining actions. With `face=None`, aiming happens when the new break starts.

`continue_guard` must return `True` at the START handoff and while the
break remains pending. A refusal raises `MiningAborted`. Check
`error.start_committed` before deciding whether to choose another target.
Only `False` confirms that this attempt never handed START to the transport.
`True` records handoff and `None` means unknown. Neither establishes that
the block changed. An unconfirmed release still requires reconnection.

A break interrupted before its matching update raises `MiningAborted`. If an
update has already matched, the old call finishes normally. A newer valid
replacement or `stop_mining()` ends a pending replacement with `MiningAborted`.
A release failure reaches the replacement caller. A new break at
the same coordinates listens for matching updates after its own start, which
can include updates caused by other players or game actions.

## Choose a tool for a specific drop

On protocol 2225 in dry, grounded survival, the ordinary ranking can retain a
confirmed held tool when it and the best eligible tool both reach the first-tick
threshold. This applies to two pickaxes or two shovels with Haste I on known
vanilla blocks. With no active effect observed, it applies to pickaxes on
netherrack and shears on oak leaves. White wool uses the normal speed ranking.
A held tool below the threshold or a missing required observation leaves the
choice to the normal speed ranking.
Equipping an ordinary selection that already matches the full confirmed hand
stack sends no equipment packet.
When all 36 main inventory slots are confirmed occupied, ranking considers
the eligible items already carried. For example, it can keep the selected
cobblestone stack when breaking an oak log. A qualifying axe still ranks
ahead of cobblestone. An observed empty slot or incomplete inventory evidence
keeps bare hands eligible under the usual rules.

Pass `prefer_held_on_tie=True` to either `bot.best_harvest_tool(position)` or
`await bot.equip_harvest_tool(position)` to prefer a confirmed held stack when
its effective score and harvest eligibility tie the best choice. For example,
the equip call can keep held cobblestone while targeting an oak log even when
a hotbar slot is empty. The score includes Efficiency and the eligibility rules
for `require_harvest`. With no observed effects and confirmed dry, grounded
survival, this option also retains the held iron shovel on observed dirt when
both qualifying iron shovels can break the block on the first tick. For example,
Efficiency III stays in hand against Efficiency IV, and Efficiency II switches
to Efficiency IV. Equipping the confirmed stack sends no equipment packet.

Pass `requested_drop_id` to `bot.best_harvest_tool(position)` or
`await bot.equip_harvest_tool(position)` to choose for an observed block and a
specific drop. Look up the item network ID with the current session's
`bot.item_registry.id_for_name()`. Passing `None` uses the ordinary ranking.
An explicit drop ID requires `require_harvest=True` and `prefer_held_on_tie=False`.

For coal, iron and diamond ores, including their deepslate variants,
request the matching ore item to select a pickaxe with Silk Touch I.
For an eligible pickaxe without Silk Touch, request `minecraft:coal`,
`minecraft:raw_iron` or `minecraft:diamond` respectively. A plain wooden
pickaxe qualifies for coal. To preserve a deepslate coal ore block,
request `minecraft:deepslate_coal_ore` with a Silk Touch pickaxe available.

For `minecraft:web`, request `minecraft:string` to select a sword or
`minecraft:web` to select shears.

The query sends no packets. An unobserved block, an unsupported combination,
or a lack of matching tools returns `None`. When the equip call cannot find a
suitable tool at the start, it sends no packets. During an explicit drop
request, the equip call checks the observed block and inventory again before
opening, transferring, or selecting. A stale observation skips the affected
write and returns `None`. Any confirmed transfer stays applied if selection
later becomes invalid. The equip call closes any inventory screen it opened.

## Equip a harvest tool from a chest

`endpilot.harvest.equip_harvest_tool_from_chest()` first searches the main
inventory for a tool for the observed block. It takes one from the allowed
chest slots if needed. Read `result.status`, `result.tool`, and
`result.transfer` together to tell whether the tool was taken and equipped.
The tutorial shows how to prepare the chest and confirm the pickup.

`endpilot.harvest.equip_harvest_tool_from_chests()` accepts an ordered
sequence of `HarvestToolChest` entries at the player's current position.
It checks the main inventory first. An empty sequence limits the operation
to that inventory. A confirmed shortage in a chest opened by the operation
allows the next attempt after the server acknowledges the close. A borrowed
window stays with its caller and ends the search at that chest. Supply runs
from the player's current position. Mining is a separate operation.

Both chest helpers accept `max_tools`, a positive integer that defaults to
one. A higher limit lets the first supplying chest provide spare tools within
its authorized source and destination slots. The helper equips the best
confirmed tool when the limit is reached, eligible stock runs out, or the
authorized destination is known full. The remaining tools stay in inventory.
Check `transfer.confirmed_count` and `transfer.stop_reason` for the actual
result. An existing suitable tool takes priority and leaves the chests alone.

Multi-tool supply uses one normal-operation timeout, including for the
single-chest helper. A rejection, unconfirmed take, or stale observation ends
the attempt with the existing receipts preserved. Interrupted calls still
expose progress on the original exception.

`HarvestToolSupply` reports the terminal `status`, ordered `attempts` as
`HarvestToolAcquisition` snapshots, and the selected `tool` if known. The
timeout applies to the entire normal operation, including waiting for another
equipment operation. Settling a submitted window operation may take longer.
Inspect `harvest_supply_progress` on an interruption and `harvest_progress`
for the interrupted single acquisition when available.

## Break one block without leaving your stance

Set `pickup_wait_timeout=0.75` to wait up to 750 ms after mining once a
single matching live drop is visible. The default uses the full action
timeout. A late spawn or an inventory update after your own take still has
the original deadline. If passive waiting expires, check for a
`pickup_unconfirmed` result with a `pending_pickup` before deciding whether
to follow the actor. The shorter window never extends the action timeout.

`await bot.collect_target_at_stance(target, stand_position=cell,
expected_item_id=item_id)` uses a `MiningTarget` with an explicit position and
face. Pass the current dry grounded foot cell in Survival and the registered
network ID of the expected drop. The SDK checks the observed block, pose and
face again before mining starts. It does not approach the block, follow the
drop, change targets, or retry. The stance check uses client observations,
not a fresh server acknowledgement. If a stationary Respawn or MovePlayer
position has not reported ground, the SDK can still verify that accepted
position against a known, dry, full supporting block and known player
clearance using the same ordinary origin proof as navigation. It does not
change the reported or predicted grounding flags or admit an airborne or
unsettled position. After a normal reconnect with no grounding report, use
ordinary navigation to the current supported foot cell first, for example
`bot.navigate(FootGoal(cell), rules=NavigationRules(prefer_feasible_ordinary=True,
max_digs=0, max_placements=0))`. Continue only on `reached` at that cell and
a still-current stationary stance. A valid current-cell route may take zero
movement frames. Do not start a new action while an earlier input release
remains unconfirmed.

In observed Survival mode, collection uses the same 6.7-block Touch face-selection budget as direct mining. This is
a limit for selecting an unobstructed block face, not a guarantee that the
server accepts a break anywhere in that range. Normal approach collection may
still prefer an adjacent stance for the subsequent pickup.

The returned `BlockCollection` can record a break even when the item does not
reach the player. `collected` requires an identified expected drop, the player's
own pickup receipt, matching main-inventory gain, and confirmed input release.
If `mining_release_unconfirmed` is true, keep the pickup evidence but reconnect
before attempting to mine again.

A freshly broken block can throw an item through pickup range and
out again. Before starting a navigation follow, collection watches
an upward launch for a ground report from the same item for up to
0.8 seconds within the existing deadline. A pickup during flight
can settle immediately. If no landing is reported, collection can
still use the latest live position. Fixed-stance collection remains
passive.

### Touch reach validation

On stock BDS 1.26.71.1 (protocol 2259), one Survival actor stayed at the
same accepted Respawn position throughout four normal dirt breaks. Ordinary
navigation first returned `reached` at the actual current foot cell with zero
movement frames. The grounding flags stayed unknown during the mining tests.

| Operation | Eye-to-face sample distance | Observed block outcome |
| --- | ---: | --- |
| Fixed collection | 5.505 | Dirt to air; one distant drop, no pickup |
| Direct mining | 5.497 | Dirt to air |
| Fixed collection | 6.501 | Dirt to air; one distant drop, no pickup |
| Direct mining | 6.501 | Dirt to air |

A screened target within the pick envelope and a target beyond it (7.497
blocks to the face center) both retained their blocks and sent no mining
START, for either method. A separate `collect_drop` then walked about 4.24
blocks, observed the selected own pickup and gained one dirt. The actor
issued no game commands during the experiment. Tested runtime source in the historical archive:
`61d7714d75d3d168a4f523bb30db03a3018e1a7b`.
Client event log SHA-256:
`e0438a499be9485a8dfa864057172bae3820467ebb1939430e8024079f4cff64`.
This verifies the sampled distances, not every server or the entire 6.7 range.
On protocol 2225, [PR #36](https://github.com/ReallocAll/endpilot/pull/36)
verified direct mining around 5.61 blocks on real BDS. Collection at extended
reach has synthetic wire-contract coverage on both protocols; the real
high-level collection experiment above is 2259 only.

## Collect scattered drops from one block

For each block, `ticks` covers both the approach to the block and movement
to pick up its drops. For example, an approach charged 50 ticks out of 240
leaves 190 for pickup. A block mined from the current stance leaves all
240 available. With no ticks left, the bot can still observe a pickup
without walking. The timeout continues to apply. Separate tool refill and
storage trips retain their own movement budgets.

For a reachable block that can yield several items, start beside it.
Use `prefer_current=True` to try breaking it from the current stance.
After a confirmed break with multiple live drops the bot can step toward
the empty source cell if it is adjacent and has dry support. A descent
may include one intermediate landing beside the target. The bot stops
when the drops disappear. Further pickup attempts use the remaining
ticks, including the cost of neutral input.

```python
result = await bot.collect_block(position, prefer_current=True, ticks=120)
if result.drop_origin_route is not None:
    print(result.drop_origin_route.status, result.drop_origin_route.charged_ticks)
print(result.status, result.confirmed_pickups, result.inventory_delta)
```

A stopped step can accompany a complete collection. Check the pickup
and inventory evidence separately. Only routes to specific item actors
appear in `pickup_routes`. The same item can have multiple routes. After
an arrival or a refused edge with controls released, a new grounded
position in another cell can restart pursuit. This spends the remaining
movement ticks, search allowance for that actor and time. Reaching the
item never substitutes for a pickup receipt. Use the fixed stance action
when the player must stay in place.

## Collect several blocks

`collect_targets` removes duplicate coordinates, then attempts the remaining
positions in the supplied order up to `count`. Omit `count` to attempt all unique
positions. Each target gets its own `ticks`, `search_radius`, and `timeout`
settings, as in `collect_block`. A result other than `collected` ends the batch.
The batch also stops if `mining_release_unconfirmed` is true: the final mining
release entered the transport but submission did not return normally. A confirmed
pickup evidence still counts. Reconnect before mining again; a new block
collection in the same session returns status `mining_release_unconfirmed`.
The returned `BlockCollectionBatch` records the results of the attempted targets. When an exception
interrupts collection,
read `collection_progress` on the original exception for any known progress.

On protocol 2225 with hashed block states, `collect_block` and `collect_targets`
can collect observed kelp with `kelp_age=0` when the same cell becomes
main-layer source water. The SDK still requires a matching kelp drop, pickup
by this player, and a confirmed main-inventory gain before reporting `collected`.
In this case `block_after` describes the water. By default, `mine_block` on a
hashed world requires observed main-layer air.

Pass a fresh `CollectionTargetQueue` as `additions` to append targets while
`collect_targets` is active. Call `additions.extend(positions)` synchronously
on the same event loop. The returned tuple contains the newly admitted
coordinates, in input order. Initial and added targets share the `count`
limit. The SDK snapshots each added target's current block when admitting it.

`BlockCollectionBatch.positions` includes admitted targets that collection
did not reach. `results` and `active` report attempted and interrupted work.
The queue seals when the batch finishes, stops, or is cancelled. Use a new
queue for each call. Empty initial input or `count=0` completes immediately.

On a local offline BDS, replace the sample coordinates with two nearby blocks
and give the bot a suitable tool in its main inventory.

```python
import asyncio

from endpilot import Client


async def main():
    bot = Client("Knight")
    positions = [(2, 64, 1), (3, 64, 1)]
    try:
        await bot.join_nethernet("http://127.0.0.1:19132", load_announced_terrain=True)
        for x, y, z in positions:
            section_y = y // 16
            await bot.wait_for_column_coverage((x // 16, z // 16), range(section_y, section_y + 1))

        try:
            print(await bot.collect_targets(positions, count=2))
        except (Exception, asyncio.CancelledError) as error:
            progress = getattr(error, "collection_progress", None)
            if progress is not None:
                print(progress)
            raise
    finally:
        await bot.close()


asyncio.run(main())
```

## Choose movement for gathering

`collect_block`, `collect_by_count`, `collect_targets`, `collect_vein_by_count`,
`collect_mixed_targets` and `collect_drop` share the same movement defaults.
The planner can use sprinting, swimming and parkour when the protocol,
terrain and player state support them. Parkour requires sprint permission.
Route edits and passage actions stay disabled.

Pass `rules` to choose a movement policy and override `search_radius` for
both the block approach and pursuit of a specific item actor. For example,
keep sprinting on dry ground while excluding swimming and parkour.

```python
from endpilot import NavigationRules

travel = NavigationRules(
    max_digs=0, max_placements=0, search_radius=12,
    allow_sprinting=True, allow_swimming=False, allow_parkour=False,
)
receipt = await client.collect_by_count(
    "oak_log", item_id=oak_log_id, count=4, radius=16,
    rules=travel, wait_for_candidates=True, work_timeout=90,
)
```

A collection can break its selected block. It cannot authorize extra digs,
placements or door operations along the route. Use `max_digs=0` and
`max_placements=0` and leave passage actions off. The short approach to
a group of scattered drops stays local and dry. An actor can fall below
its initial landing, so the vertical search can grow to include its new
support. The original time and input budgets still apply.

## Check a collection before continuing

Each `BlockCollection` reports `release_unconfirmed` for movement and mining
controls and `effect_unconfirmed` for a possible break, pickup inventory
change or outstanding transfer. Check both before starting another action.
A pending drop alone does not imply an inventory change. For a chest
transfer, `RangeTransferResult.effect_unconfirmed` identifies a missing
verdict or a successful request with no confirmed quantity. Keep confirmed
gains when inspecting an interruption.

## Collect by item count

`await bot.collect_by_count("oak_log", item_id=oak_log_id, count=4, radius=8)`
uses the block selectors from `find_blocks` and a separate session item
network ID for the expected drop. Look up `oak_log_id` with
`bot.item_registry.id_for_name("minecraft:oak_log")` once the registry is
available. At the start of the call, it snapshots observed matching
blocks within `radius` of the floored predicted feet in distance order.
Candidate refreshes keep that same center even after movement. It tries each
coordinate once and skips a block if its observation changes before START in
the same world generation. An unreachable or range-limited face search
before any movement, storage trip or mining input also skips that candidate.
If another player takes all the requested drops from a source, the batch
can try the next candidate once input is released and the requested item
count is known to be unchanged. The original result remains
`taken_by_other` and earns no credit. Explicit target lists retain their
original order and stop at the failed source.

Both counted methods can also continue after a pickup timeout when the
break is confirmed, the original single-unit drop remains visible,
controls are released and the requested stock is unchanged. This needs a
complete main inventory and a batch without chest operations. The bot
rechecks its stance, tracks the original item actor and pairs pickup
events with unit gains across attempts. An ambiguous interval stops
further mining. Keep unrelated writes to the same item out of this
interval. Bedrock does not attach a shared transaction ID to these events.

A delayed gain updates the original row to `collected` while retaining
`timed_out=True`. It can meet the request before the next mining start.
If the next block was already broken, both gains can count. Only the
observations up to the return of the batch are included.

The result retains the reason for each skip. A partial move, unknown route,
or exhausted search budget stops the batch for caller review. `ticks`, `search_radius`, and `timeout`
apply to each attempt as in `collect_block`.

The same operation is available as `player.world.collect_by_count` on a
`Bot`. When calling just after spawn, use `wait_for_candidates=True`. An empty
partial cache then waits for terrain updates until a match appears or the
original sphere is known to be empty. No extra chunk requests are sent.
A timeout raises `TimeoutError` with `collection_progress`.

Read `receipt.stop_reason` separately from `receipt.search_complete`.
The latter describes coverage at the last scan. `source_blocks` retains
the requested names or runtime IDs in order, including when no target ran.
A vein search uses a seed and reports `source_blocks=None`.

| Stop reason | Evidence |
| --- | --- |
| `count_reached` | Confirmed gains met the count. Inspect effect and release flags before starting another action. |
| `work_timeout` | The shared deadline prevented dispatch of an admitted target. |
| `target_stopped` | An attempt ended the batch. Inspect the last result's status and timeout flag. |
| `candidates_exhausted` | No further candidates were available in the observed search. Coverage may be incomplete. |
| `interrupted` | An exception or cancellation carries a partial receipt in `collection_progress`. |

Pass `work_timeout` to share an allowance across the initial wait, new
targets, mining starts, pickup waits and drop pursuit. The initial wait also
respects `timeout`. Drop pursuit keeps its actor-bound navigation, including
routes to a lower landing, within the remaining time and movement ticks.
Already submitted actions and cleanup can outlive the allowance. Inspect `collected_count` even when the request falls short.

Pass `refresh_candidates=True` to check the cache again when the bot has
tried the last candidate and still needs more items. Each check uses the
initial search center, radius and block selectors. It sends no packets and
ends the collection if there are no new matching coordinates. A coordinate
admitted in an earlier round cannot be admitted again. `positions` lists
all admitted coordinates in round order, with distance order within each
round. `results` lists attempted and skipped coordinates in that same
order. A terminal failure or timeout still ends collection, even on the last
candidate of a round. With refresh enabled, an unconfirmed tool refill
or an approach that was stopped or exhausted its budget ends collection
even if the target also changed.

For `minecraft:web` targets, both counted methods use the requested item to
choose the tool. Request `minecraft:string` to use a wooden, stone, golden,
copper, iron, diamond, or netherite sword. Request `minecraft:web` to use
shears. The same requirement applies to authorized refill chests. The bot
checks the equipped tool again before starting to mine. A confirmed shortage
ends the attempt with `tool_unavailable` before mining.

For coal, iron and diamond ores, including their deepslate variants,
both counted methods apply the [same Silk Touch rules](#choose-a-tool-for-a-specific-drop)
to inventory tools and authorized refill chests. The pickaxe's enchantments
must be readable. Fortune pickups count by the actual quantity confirmed in
inventory.

Read `CountedBlockCollection.collected_count` for the quantity of `item_id`
attributed to the targets and confirmed in the main inventory. A pickup or
several pickups received together can exceed the remaining count.
`results` contains the evidence for each attempted or skipped block.
Each `BlockCollection.drops` keeps the new item actors observed in the
harvested cell, including drops of other items. For example, when mature
wheat yields wheat and seeds, a request for wheat pursues the wheat actor.
When several actors have the requested ID, matching pickup receipts can
confirm their combined quantity. Receipts for known same-ID actors outside
the harvest are accounted for separately when the inventory gain matches
the observed receipts. If a later pickup cannot be attributed, the result can
report `ambiguous_drop` while retaining the quantity already confirmed for
the target. A timeout while some actors remain can likewise retain confirmed
progress. The remaining count is checked before following another actor.

The pickup packet names the actor and the collector. It carries no stack count
or source block. A bag increase alone cannot establish the source of items
from a changed or partially picked up stack. The SDK uses the stack quantity
it can match to the observed actor and pickup. If no requested actor
appears, the bot waits until the observation window ends without pursuing
other items. The result is `drop_unobserved` unless the bot confirmed its
pickup of the sole observed drop and its matching inventory gain. In that
case it reports `collected` with `timed_out=True` and credits zero toward
the requested count. `BlockCollection.confirmed_pickups` lists the original
actors with an own Take and matching inventory gain. These receipts survive
timeout and release failure. `pickup_drop` returns the sole confirmed actor
when there is exactly one, and `confirmed_item_count(item_id)` totals their
attributable quantities for the given item.
An interrupted call attaches its evidence to the exception as
`collection_progress`.

`await bot.collect_vein_by_count(seed, item_id=diamond_id, count=3)` uses
`find_block_vein` to snapshot connected blocks from `seed` in breadth-first
order. It accepts the same `max_blocks`, `max_distance`, and `flood_radius`
bounds as the search. `search_complete` describes that initial search. The
bot attempts the known candidates even if the search was incomplete and
uses the same count and stopping rules as `collect_by_count`. An unresolved
seed within the dimension's bounds yields an empty result with
`search_complete=False`. Observed air or a position outside the known height
yields an empty result with `search_complete=True`. An interrupted call
includes the initial search completeness in `collection_progress` if the
search finished. For `collect_by_count`, `search_complete` describes the last radius search.

## Refill harvest tools while collecting

`collect_targets`, `collect_by_count`, and `collect_vein_by_count` accept
`tool_chest=HarvestToolChest(chest_position, chest_slots=range(4, 7),
inventory_slots=range(14, 16))`. Import `HarvestToolChest` from
`endpilot.harvest`. If the bot confirms it lacks a required tool, it can
visit that chest once for the target and take a suitable tool from the
authorized slots. It waits for the chest to close before returning to the
target.

Pass `tool_chests=[first_chest, second_chest]` to authorize several entries
in order. The bot snapshots the sequence at the start of the call and tries
each entry at most once per target. An empty sequence disables refills.
Supply only one of the two options.

The bot tries the next entry after a confirmed shortage in the authorized
slots and a matching close of the window it opened, or after finding the
chest unreachable before clicking. It checks that the target and world
generation still match and that no window is open or opening before trying
another chest. An uncertain approach, transfer or close ends the attempt.
A counted collection also stops if the target changes during an unsettled
refill.

Read each block result's `tool_acquisition` for the final refill outcome.
With `tool_chests`, `tool_refill_attempts` contains the ordered immutable
tuple of `(chest, acquisition)` pairs. An acquisition can be `None` if the
attempt ended before an outcome was observed. The exception's
`collection_progress` includes known refill evidence in the attempted
results and the active target.

## Replenish a missing harvest tool

Use a local BDS with NetherNet HTTP signaling.
Prepare the platform and single chest at the positions from the container
tutorial. [Prepare a chest](../tutorials/containers.md#prepare-a-chest)

Save the example below as `replenish_pickaxe.py` and run
`python replenish_pickaxe.py` from the script directory. At the prompt,
prepare the chest, clear the bot's inventory, put an iron pickaxe in chest
slot 4, and place a diamond ore block nearby. Press Enter to transfer.

```text
replaceitem block 9 220 8 slot.container 4 minecraft:iron_pickaxe 1
setblock 12 220 8 minecraft:diamond_ore
```

```python
import asyncio

from endpilot import Client
from endpilot.harvest import equip_harvest_tool_from_chest


async def main() -> None:
    chest = (9, 220, 8)
    ore = (12, 220, 8)
    bot = Client("Knight")
    try:
        await bot.join_nethernet("http://127.0.0.1:19132")
        await asyncio.to_thread(input, "Prepare the tool chest and ore, then press Enter. ")
        await bot.wait_for_position_sync()
        await bot.request_sub_chunk(ore)
        await bot.wait_for_column_coverage((0, 0), range(13, 14))

        result = await equip_harvest_tool_from_chest(
            bot, ore, chest=chest, face=4,
            chest_slots=range(4, 5), inventory_slots=range(14, 16),
        )
        print("Tool:", result.status, result.tool)
        if result.transfer is not None:
            print("From tool chest:", result.transfer.confirmed_count, result.transfer.stop_reason)
        if result.status == "equipped":
            collected = await bot.collect_block(ore)
            print("Collect:", collected.status, collected.inventory_delta)
    finally:
        await bot.close()


if __name__ == "__main__":
    asyncio.run(main())
```

With an empty inventory and the prepared chest, expect one confirmed pickaxe
transfer and `equipped`. The separate collection step reports `collected`
and an inventory increase of one when the server confirms the bot picked up
the diamond. A suitable tool already in the main inventory is equipped
without opening the chest.

Supply a currently reachable chest, its face, and the allowed source and
destination slots. The destination range constrains the take. Equipping
then uses normal hotbar selection. The helper closes a window it opens.
If you pass a chest you already opened, close that window yourself before
starting another activity. Check `status` and `transfer` together because a
confirmed take can precede an equipment failure. A timeout, cancellation, or
connection failure can carry the known outcome on the exception as
`harvest_progress`.

To check reachable supply chests in order, pass them to
`equip_harvest_tool_from_chests` with their own authorized ranges.

```python
from endpilot.harvest import HarvestToolChest, equip_harvest_tool_from_chests

result = await equip_harvest_tool_from_chests(
    bot,
    ore,
    chests=[
        HarvestToolChest(first_chest, range(4, 5), range(3, 4)),
        HarvestToolChest(second_chest, range(6, 7), range(3, 4)),
    ],
)
print(result.status, result.attempts)
```

The caller supplies chests reachable from the current position. After a
confirmed shortage, the next chest is considered once an operation-owned
window has closed with server confirmation. A borrowed chest stays open
and ends this call. Supply stops after an equipped tool or any uncertain
result. Start collection separately after checking `result.status`.

Pass `max_tools=2` to either helper to request one equipped tool and an
optional spare. Authorize sufficient destination slots to receive both.
The helpers take up to that number from the first chest that supplies a
tool. If its stock falls short, examine `transfer.confirmed_count` and
`transfer.stop_reason` on the acquisition. In the ordered helper, that
acquisition is in `result.attempts`. A suitable tool already in the main
inventory ends supply before opening a chest.

## Free inventory space during collection

Pass a `CollectionStorage` to `collect_targets`, `collect_by_count`, or
`collect_vein_by_count` to authorize a chest trip during a target attempt.

```python
from endpilot import CollectionStorage

storage = CollectionStorage(
    chest_position,
    "minecraft:cobblestone",
    inventory_slots=range(4, 5),
    chest_slots=range(0, 1),
    additional_positions=(backup_chest_position,),
)
batch = await bot.collect_targets(positions, storage=storage)
```

Pass one exact registered name or transferable network ID, or a nonempty
tuple of these selectors. The bot validates every selector against the current
session before starting the batch. A name and ID for the same item authorize
that item once. Inventory slot order determines which stack is selected.

The bot considers storage after observing the break and a single new drop
that is still present. Counted collection applies this check to its unique
requested drop and uses the configured item for the chest transfer.
It checks all 36 main inventory slots for a settled
server snapshot with no available space for that drop. An empty slot or a
same-item stack with possible spare capacity keeps collection on its usual
pickup path. The trip uses the remaining break and pickup timeout and the
target's movement and search budgets.

For storage after a break the bot chooses the first eligible authorized stack
in `inventory_slots` and attempts to store that entire stack in `chest_slots`.
Omit `additional_positions` for a single chest. Every listed chest uses the
same authorized item and slot ranges. When several chests are authorized,
the bot chooses the nearest untried chest by straight-line distance from its
observed feet to the block center, breaking ties in the configured order.
It tries another only after confirming no room, making zero transfer
requests, and receiving the matching acknowledgment of its own window
close. The original drop and source stack must still qualify.

After confirming the whole transfer and receiving the chest's matching
close, it continues with the original drop. The batch advances only after
the bot confirms its own pickup of that instance and the matching inventory
gain. Counted collection continues to count confirmed pickups even when the
same item was stored during the detour.

Set `before_dig_when_full=True` to check inventory before each target.
All 36 main slots must have settled observations. If every slot is occupied,
the bot stores each whole stack of an authorized item from `inventory_slots`,
in slot order. Before each write it checks that the registered identities still
match the batch authorization.
One authorized chest must have room for the entire source stack. The bot
prefers one destination slot and may use several authorized slots in the same
chest. It can try the next authorized chest after confirming insufficient
capacity for the current source and closing its own window. A partial transfer,
unsettled result, or slot identity change stops preflight storage.

The bot waits for its chest close and verifies an empty main slot before
starting the break. If it cannot establish these conditions, the target
reports `storage_unconfirmed`. A main inventory with a known empty slot
uses ordinary collection. The option defaults to `False`.

Read `BlockCollection.storage_attempt` for the last storage result. A
multi-chest trip also records the ordered `(position, result)` pairs in
`storage_attempts`, including confirmed and pending transfer steps. Preflight
storage records these pairs for each attempted source stack, so the same chest
can appear more than once. When storage after a break stops short, the batch
ends with `pickup_unconfirmed`, or with
`storage_incomplete` if the original pickup was already confirmed. The
exception's `collection_progress` includes known storage and pickup evidence
for the interrupted target.

The same three methods accept `storage` in scripts started with `python_repl`.
Import `CollectionStorage` inside the script and pass it as shown above.
Inspect `storage_attempts` on the SDK result. Read `attempt.transfer.confirmed_count` when a
transfer exists. A pending step retains its request ID with an unknown
confirmation. If an interruption with `collection_progress` goes uncaught,
`python_status` includes it under `error.attributes.collection_progress`.

## Collect an observed drop

Each `bot.observed_drops` entry includes `item_stack`, a `HeldItemStack`
copied from the spawn packet. Use its numeric `item_id`, `count`, `aux_value`,
`block_runtime_id`, and `user_data_buffer` to distinguish stacks of the same
item, including stacks with different custom names or enchantments. The drop's
`item_id` identifies the item by name when known. `item_stack.net_id` is
`None` when the server omits the stack network ID.

`wait_for_item_pickup()` provides the latest observed drop snapshot as
`pickup.item`. It is `None` for a pickup whose drop was outside the bot's
observations. To observe what entered the inventory, use inventory observations.

`await bot.collect_drop(runtime_id, ticks=120, timeout=15)` approaches an item
from `bot.observed_drops` and returns an `ItemPickup`
when the server reports that this player took the bound actor. Check inventory
income separately. For a grounded item one block above the player, the bot
can wait beside the ledge when the standing space and the gap at item height
are clear. It never walks into the ledge to force a pickup.
A grounded item can overhang a block edge. With live dimensions and scale
for a standard item, the bot checks for positive overlap with a known
support at the exact resting height. This never establishes player footing
or replaces the server pickup event.

If you start the approach while airborne, the bot waits for a usable
standing position within the original timeout. It checks the same item
again on landing before planning from the new position. Waiting uses no
movement ticks.

If the same item falls into a pit after the player starts moving, the bot
can widen its vertical search to include the new supported position. It
keeps the original search, input and time budgets. A changed target just
before a jump cancels that launch. The bot can plan a new approach once
the item has support again. A replacement actor with the same ID cannot
take over the original request. Reaching a waiting stance still requires
a separate server Take for pickup success.

For example, `await bot.collect_drop(drop, timeout=15, park_timeout=0.5)`
allows up to half a second for a matching Take once the approach parks
before sending any input. This applies when a search for the same grounded
item is unreachable or unresolved. With `allow_swimming=False`, it also
applies when the item has no usable landing and its reported center is
in observed still water below the starting feet. A falling item above the
water does not start the grace period.

Omit `park_timeout` to keep watching for a new route. Search, an approach
already in motion, and release continue to use the original deadline. On timeout, pickup progress
still reports any correlated Take and current release evidence.

When a planned gap jump lacks live launch evidence, the
next search can prefer an alternate approach. The bot remembers up to two
such edges for this action while terrain and motion evidence stay current.
A failed launch never confirms ground contact. Direct movement, replanning
and the final approach share the original movement and timeout budgets.
Pass `ticks=0` to wait for the pickup without walking.

### Observe pickups during another action

Use `PickupWindow` when a player may pick up and spend the same material
during one action. Open the window before the drops appear and keep it
open through any wait for the player to settle. It sends no input.

```python
from endpilot import PickupWindow

async def observe_route(client, goal, rules, item_id):
    with PickupWindow(client, item_id) as window:
        result = await client.navigate(goal, rules=rules)
        pickups = window.read()
    if pickups is not None:
        for pickup in pickups:
            print(pickup.appearance.position, pickup.take.item_runtime_id)
    return result, pickups
```

Each read returns a snapshot in pickup order. An empty tuple means no
matching Take was observed. A record binds the first appearance to the
local player's Take of that same actor and stack. Other players' Takes
and known unrelated materials are ignored. An unknown own Take, a matching
item already visible at the start, or ambiguous actor reuse can invalidate
the interval. An invalid or closed window returns `None`. Dimension changes
and session end close it automatically. Use a short context because the
window remembers item identities until it closes.

An appearance position alone cannot establish which action produced a
drop. Check the action receipts separately. To reconcile a material
balance, compare the starting count plus observed pickups minus confirmed
spending against the final inventory. Account for other changes to that
material before drawing conclusions.

### Reconcile a batch of pickups

If several drops can arrive together, open a window with
`track_inventory=True` before the action. Keep spending, transfers and
other sources of the same material out of this window.

```python
from endpilot import PickupWindow

async def observe_gains(client, item_id, action):
    with PickupWindow(client, item_id, track_inventory=True) as window:
        await action()
        return window.read(), window.read_settled()
```

`read_settled()` returns the most recent prefix of Takes whose total
quantity matched the main inventory increase at a completed receive
batch. For example, two one-item Takes can match a single increase of
two. If another item is taken before its inventory update arrives,
`read()` includes it immediately and `read_settled()` still returns the
first two. Both methods return `None` if the window is invalid.

This is a snapshot, so allow time for the server's updates. A missing
initial inventory snapshot or a gap in observation prevents new matches.
A match describes past income. Check current stock separately before
using it. The server does not link an inventory update to a specific
action, so also verify the source and effect of the action.

### Match a pickup to an inventory gain

Use `PickupInventory` when a single-item drop must explain a specific
inventory increase. Start observing before either packet can arrive.
Pass the observed drop itself to bind its original actor. Avoid transfers,
crafting or competing pickups of the same material during the interval.
The server sends no shared transaction ID for these two events, so
adjacency alone cannot resolve concurrent causes.

```python
from endpilot import PickupInventory

async def pick_up_one(client, drop):
    item_id = drop.item_stack.item_id
    with PickupInventory(client, item_id) as observed:
        before = client.inventory_count(item_id)
        take = await client.collect_drop(drop)
        gain = await observed.wait_for_gain(take, timeout=5)
        if gain is None:
            return None
        gains = observed.read((take,), required=take, interval=(before, gain.after))
        return gains[0] if gains else None
```

`wait_for_gain()` waits for the inventory change paired with that exact buffered
Take. A previous pickup of the same item cannot satisfy the wait. It leaves
the pairs available for `read()`. A deadline raises `TimeoutError`. An absent
Take, invalid observation or mismatched pair returns `None`.

Each `PickupGain` contains the original `take` and the inventory counts
`before` and `after`. A pickup and its unit increase can arrive in either
order. Use `read(..., allow_stacks=True)` to match one pickup of a
larger stack to a single increase of that exact size. A combined
increase of two cannot prove two individual pickups.
An unconfirmed gain can still accompany a completed pickup. Check the
inventory and the original receipt before attempting further actions.

For several outstanding drops of one item, set `max_pending` to the number
of pairs to buffer. Pass the original pickup objects, including any late
`pending.own_take` events, in the first argument to `read`. With `required`
and `interval`, a mismatch returns `None` and consumes nothing. Without
them, the call consumes the matching prefix and returns an empty tuple
when no pair is ready. Previously consumed events are never replayed.

An incomplete inventory, unidentified own pickup, ambiguous order or
overflow can invalidate observation. Check `observed.invalid` before
waiting for more events. The context manager removes subscriptions on
exit. Dimension and connection changes close the observer automatically.
Optional synchronous callbacks receive each relevant pickup or `None`
for a count change via `on_change`, and automatic closure via `on_close()`.

## Collect blocks and existing drops together

Pass block coordinates and current item snapshots from `bot.observed_drops`
to `bot.collect_mixed_targets()`. Targets are deduplicated before the optional
`count` limit. A drop is bound to its observed instance by its runtime and
unique IDs. Each item leg uses the same ground approach with the supplied
`search_radius`. The returned `MixedCollectionBatch.results` contains the attempted
prefix, ending at the first target whose result differs from `"collected"` for
a block or `"picked_up"` for a drop. Inspect `collection_progress` if the batch
raises.

## Fish with an observed fishing rod

Select the rod and aim at water with `look_at()`. `await bot.fish()` casts,
observes a bite on the owned hook, and reels. For individual steps use
`cast_rod()`, `wait_for_fishing_bite()`, and `reel_rod()`.
`bot.fishing_hook` exposes the currently observed owned hook. Use
`cancel_fishing()` to recall it and confirm removal, including while a bite
wait is pending. `fish()` attempts the same cleanup if the bite wait times out
or is cancelled. A local rejection leaves the hook's first reel available.
Once a reel reaches the transport, later reels and cancellations for that hook
wait for removal. A disconnect or reader failure invalidates the hook and raises
`ConnectionError` in fishing actions.

A `FishingResult` records hook removal, observed bite, matching fishing drops
and pickup pairs `(item_runtime_id, collector_runtime_id)`. A result of
`received` carries the quantity confirmed by the personal pickup and a
matching main-inventory increase at the end of the reel window. The pickup
record remains available when a later inventory response reduces that gain.
BDS sends the fishing-drop flag and leaves the drop's owner
unspecified, so the item fields record what was observed. Observations can
report ambiguity, an unconfirmed pickup or inventory change, an empty reel,
or an interrupted reel. `reel_rod(timeout=...)` bounds the observation window.

### Configure the fishing handler

Use `Client(builtin_handlers={"fishing": False})` to disable fishing, or pass
`None` for the same behavior. Omit the key or use `True` to use the default
handler. Once joined, the disabled fishing actions, bite wait, and
`fishing_hook` raise `RuntimeError("fishing is disabled")`. Raw packet
subscriptions, entity observations, chat, and inventory are available
independently. With fishing enabled, `inventory_enabled=False` still allows
observing the hook and waiting for a bite. Casting, reeling, cancellation, and
`fish()` require inventory.

A synchronous factory receives `(packets, default)` for each join before the
initial spawn callback. Return the default `Fishing` handler or a fresh
`FishingHandler` implementation. The protocol and `FishingFactory` type are
available in `endpilot.fishing`. A replacement provides a synchronous `hook`
property and `close()` along with the five asynchronous fishing methods. It can
delegate to the default to reuse hook ownership and pickup confirmation.

Client owns the handlers and the connection. The replacement borrows the default
and packet connection for that join and releases its own subscriptions in
`close()`. Client closes the replacement, the default, and then the connection
when it tears down the session. If the factory returns the default, Client closes
it once. If the factory raises before returning, it cleans up resources it
acquired itself.

## Collect blocks and store the pickups in a chest

On a local offline NetherNet server, give the bot an iron pickaxe and start it
near two diamond ore blocks and a chest on walkable terrain. Use the address
and coordinates for your world. The task collects the blocks in order, then
approaches the chest and stores the confirmed diamond pickups in slot 0.

```python
import asyncio

from endpilot import Client
from endpilot.collect_and_store import collect_and_store


async def main():
    bot = Client("Knight")
    positions = [(12, 220, 7), (13, 220, 9)]
    chest = (3, 220, 12)
    try:
        await bot.join_nethernet("http://127.0.0.1:19132", load_announced_terrain=True)
        for x, y, z in (*positions, chest):
            section = y // 16
            await bot.wait_for_column_coverage((x // 16, z // 16), range(section, section + 1))

        result = await collect_and_store(
            bot, positions, item="minecraft:diamond", chest=chest,
            chest_slots=range(1), ticks=320, search_radius=15,
        )
        print(result.picked_up_count, result.stored_count, result.stop_reason)
    finally:
        await bot.close()


asyncio.run(main())
```

`picked_up_count` is the quantity confirmed by the bot's matching pickups.
`stored_count` is the quantity confirmed by matching changes in the inventory
and the chest. If the bot picks up two diamonds and slot 0 has room for only
one, the result is `2`, `1`, `destination_full`.

To run the same task over MCP, launch the stdio server from the SDK source directory.

```sh
python -m examples.collect_and_store_mcp
```

Call `connect` once with the server URL and player name. If terrain is
missing, use `request_sub_chunk` to request the sections along the route
and `get_block` to check the chest. To discover nearby ore without its
coordinates, call `find_observed_blocks` with `{"name": "diamond_ore"}`. It
returns up to 16 positions within 16 blocks and only searches the cache by
default. Set `"load_nearby": true` to request up to three nearby,
server-announced sections at the player's current height and wait up to six
seconds. It does not explore or request sections above or below. An empty
result with `complete: false` does not rule out more ore. Pass the returned
`positions` and the known chest to `start_collect_and_store`.

```json
{
  "positions": [[12, 220, 7], [13, 220, 9]],
  "item": "minecraft:diamond",
  "chest": [3, 220, 12],
  "chest_slots": [0, 1],
  "ticks": 320,
  "search_radius": 15
}
```

Call `observe_collect_and_store` to read the current phase and confirmed
counts. `stop_collect_and_store` cancels the task and waits for it to settle,
returning any confirmed partial counts. A transfer step with `confirmed: null`
has insufficient evidence to determine the quantity moved, even if
`stored_count` is zero. After disconnect cleanup, `observe_collect_and_store` returns the last
settled report with `detached: true`, even after reconnecting. Save it before
starting another run or closing the MCP process. A detached report cannot
resume a task or establish the new session's inventory. Reconnect with the
same player identity and inspect both affected slots before retrying.
[MCP server example](../../examples/collect_and_store_mcp.py)
