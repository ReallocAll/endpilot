# Inventory and items

## Check inventory coverage

`client.inventory_observation_epoch` is `None` while a main inventory slot
is unknown or a failed slot update still needs a fresh observation. Once all
36 slots are known, the value is an integer. Compare it before and after
an action on the same connection to detect gaps, even if a later update
restored the missing slot. Ordinary changes to known counts keep the same
value. Coverage alone cannot identify the source of a gain. See
[match a pickup to an inventory gain](gathering.md#match-a-pickup-to-an-inventory-gain).

## Look up vanilla stack capacities

`vanilla_item_stack_limits(protocol=2225)` returns a new read-only snapshot
from exact namespaced item names to their vanilla stack capacities. Keep the
snapshot for repeated lookups. Paper stacks to 64, snowballs to 16, and iron
pickaxes to 1. Lookup is local and sends no packets. Protocols without
a bundled or derived capacity table raise `ValueError`.

Use the current session's item registry to resolve an observed stack's item
ID before looking up its capacity. For example, for a known occupied slot:

```python
from endpilot import vanilla_item_stack_limits

stack = bot.inventory_slots[slot]
registry = bot.item_registry
name = registry.name_for_id(stack.id) if registry is not None else None
limits = vanilla_item_stack_limits(bot.protocol.number)
limit = limits.get(name) if name is not None else None
room = max(0, limit - stack.stack_size) if limit is not None else None
```

A stack of 15 snowballs has room for one more at the vanilla limit. An
unregistered item ID or an item name outside the catalog yields `None` in
this example. The mapping describes vanilla behavior. A server may use
different limits, so check its transfer verdict when moving items.

## Select a carried item

Use `await client.select_hotbar_item(item_id)` or
`await bot.inventory.select_hotbar_item(item_id)`. Get the numeric ID from
the joined session's item registry. An already selected match needs no input.
Otherwise the first available match in slots 0–8 is selected. The result
is a held-item snapshot for the next input. A conflicting change during
selection raises `RuntimeError`. Check the subsequent action's own receipt.

A missing or unsettled stack yields `None` when no other match is available.
The call never rearranges inventory. To choose a specific stack by slot or
metadata, inspect the inventory first and use `select_hotbar(slot)`.

On supported Survival sessions (2225 or 2259), call
`await endpilot.hotbar.ensure_hotbar(client, item_id, deadline)` to find an
already observed hotbar slot or quick-move an observed main inventory stack
into the hotbar. Use a `time.monotonic()` deadline. The helper opens and closes
its own personal inventory screen only when a move is needed. It returns
`(slot, None)` for an existing hotbar item, `(slot, "SUCCESS")` for a confirmed
move, or `(None, reason)` when no slot can be confirmed. A missing source yields
`(None, None)`. Use `select_hotbar(slot)` separately to hold the item.

## Read item snapshots in MCP scripts

In `python_repl`, use the SDK item records directly. Convert raw item
data with `item.user_data_buffer.hex()` for a JSON result.

The script Client supports `move_inventory_stack`, `quick_move_window_slot`, `swap_window_slot_with_hotbar`,
`distribute_cursor`, and `collect_to_cursor` as described in
[Organize window slots](#organize-window-slots). Quick move, distribution,
and collection expose `confirmed_count`, ordered `steps` and `stop_reason`.
On interruption, read confirmed steps from the exception's
`transfer_progress` when present. Hotbar swap returns the matching verdict
with its request ID, or `None` for a no-op.

## Move items between an ender chest or shulker box and main inventory

On protocol 2225, observe the ender chest or vanilla shulker box block before
opening it and wait for the current window's full 27-slot contents. Use `transfer_range()`
with `direction="take"` or `direction="put"` to move items between the
storage block and main inventory, including the hotbar. Use `transfer_item()` to
wait for the contents and consider all slots in both inventories. Both
helpers fill compatible stacks before using observed empty slots.

Shulker box transfers support the undyed box and all 16 vanilla colors. The
window uses the slots of the exact block observed when it opened. Reopen after
an observed replacement, color change, or layout change. Check the result
before reusing a slot with a pending transfer.

An ender chest reads the player's personal storage. Opening another ender
chest reads the same storage, including across dimensions. A request still
in flight can hold a personal slot across reopening. Check
`confirmed_count` and `stop_reason` before issuing the next transfer.

## Close an owned window

Keep the object returned by the open operation. Call
`closed = await bot.close_container(expected_window=window, timeout=3)`.
Before continuing, check both `closed is window` and `bot.open_window is None`.
A replacement can reuse the same numeric ID. An exact-window call never
closes that replacement and joins an outstanding request without resending.

After cancellation or an error, `bot.container_close_requested(window)`
returns `False` only for a live, matching window whose close has not reached
the submission callback. Bounded cleanup can still request that exact close.
`True` means a close may already be in flight. It does not establish a server
receipt. `None` means the session or exact window is no longer available.

## Use a virtual container

On protocol 2259, a server script can open an in-memory inventory with no
backing block or entity. EndPilot cannot open one by coordinate or by ID. Use the
interaction or command the server provides, then await
`bot.wait_for_virtual_container()`. If a non-closing virtual window is already
active, this returns it immediately.

```python
window = await bot.wait_for_virtual_container(timeout=15)
print(window.title, window.session_id)
slots = await bot.wait_for_container_slots()
# Assuming slot 0 has items and main inventory slot 4 can receive them:
reply = await bot.take_from_container(0, 4, amount=2)
print(reply.result.name)
await bot.close_container(expected_window=window)
```

`open_window.container_type` is `VIRTUAL_CONTAINER` and `position` is `None`.
`session_id` identifies one opening within this connection; it is distinct from
`container_id`, the window ID used by inventory updates. A reopened screen
has a fresh `session_id`, even when it represents the same server-side
container. Each window starts with 1–54 observed slots from its open packet;
indices are zero-based. `subscribe_container_slot_changes` reports subsequent
updates, including server script changes.

Use `take_from_container` and `put_into_container` for direct moves between
an observed virtual slot and a main inventory slot (0–35). These return the
matching server verdict. Check the verdict and observe both inventories, just
as for an ordinary container. Conflicting slot observations and receipts leave
the affected slots unconfirmed until fresh server slot observations arrive,
even if the verdict was `SUCCESS`. Coordinate, chest range and cursor helpers do not
apply to virtual containers. `close_container` waits for the server
confirmation; `wait_for_container_close` observes it without asking the server
to close and returns a typed `VirtualContainerClosePacket` for virtual windows.

The same APIs are available in `python_repl`. See the
[offline container tests](../../tests/test_virtual_containers.py) for examples of window lifetimes.

## Move items within a storage window

Call `transfer_container_range()` with two non-overlapping ranges in an
active 27-slot ordinary chest, trapped chest, barrel, vanilla shulker box,
or personal ender chest, or in a double chest or double trapped chest with
54 slots. Both halves must be the same chest type, and the SDK must observe
their pairing before the window opens. For an ender chest, the SDK must
observe the block before opening and receive the complete 27-slot contents.
On protocol 2225, the two ranges can also be in the complete cargo layout
of the same tracked chested donkey, mule, or llama. Use slots `1` through
the last reported slot. Slot `0` holds the saddle or carpet.
For a visible chest minecart, open its bound entity window and wait for
all 27 slots. Both ranges address its cargo in `range(27)`.
Use `await bot.wait_for_container_slots()` after opening the window. The
helper fills compatible stacks before using observed empty slots and can
move items across multiple stacks. Check `confirmed_count` and
`stop_reason` before continuing, especially after a partial move.
[Choose ranges and interpret partial results](#choose-ranges-and-interpret-partial-results)

### Move ranges from MCP scripts

Call the same methods on `bot` in `python_repl`.

```python
async def main(bot):
    return await bot.transfer_container_range(
        item="minecraft:paper", count=6, source_slots=range(20, 22), destination_slots=range(29, 31),
    )
```

This example uses the server's slot order in a double chest. Use
`await bot.transfer_inventory_range(...)` with the same keyword arguments
and two non-overlapping ranges within `range(36)` for main inventory.
Open the player inventory screen or, in protocol 2225 survival, keep an
observed ordinary single chest, brewing stand, furnace, smoker or blast
furnace open after receiving its complete slot layout. Both ranges address
main inventory. Closing or replacing the window or changing game mode stops
the remaining steps and preserves the count already confirmed.

Use `await bot.transfer_range(direction="put", item=..., count=...,
source_slots=range(...), destination_slots=range(...))` to move from main
inventory into the open storage window. Use `direction="take"` with the
source range in the window and the destination range in main inventory.
Use `await bot.transfer_item(direction=..., item=..., count=...)` to wait
for the contents and consider the full transferable ranges.

When merging into an occupied slot, range transfers use the negotiated
protocol's stack limits. On protocols other than 2225, the live item map
must match the vanilla export. For 818 and 859, only a name set is available,
so the SDK checks the entire set and resolves IDs from the session.
An unknown capacity can leave a transfer at `unobserved` when no empty
destination is available. An empty slot can still accept an existing stack.

On protocol 2225, a tracked chested donkey or mule must report a full 16-slot
equipment window. Use `range(1, 16)` for its cargo and `range(36)` for main
inventory. `transfer_item` chooses these ranges automatically and leaves the
saddle slot untouched. For a tracked chested llama with a complete
strength-based layout, use `range(1, width)` with the reported window width.
`transfer_item` uses that range automatically and leaves the carpet slot
untouched. If the animal loses its chest, open a new window and wait for its
full cargo contents before transferring again.

These methods accept `timeout` and use the SDK's default matching with
`match=None`. Python predicate callbacks are supported.

The returned snapshot includes `requested`, `steps`, `confirmed_count`, and
`stop_reason`. Each ordered step reports its slots, requested quantity,
confirmed quantity, request ID, and verdict. A `confirmed` value of `None`
means the amount is unknown. A rejected step can confirm zero. When the SDK
supplies progress on a timeout or local cancellation, the script can read
`error.transfer_progress`. Uncaught errors may include
`error.attributes.transfer_progress` in `python_status`.

## Transfer through dispensers, droppers, and powered hoppers

Open the block with `open_container()` and wait for
`wait_for_container_slots()`. The bot needs an observation of the primary
block at the window position. Use `range(9)` for the dispenser or dropper
side of `transfer_range()`, and `range(5)` for the hopper side. Narrow
the range to select particular slots, or call `transfer_item()` to wait for
and use the full window.

Power a block hopper before transferring and keep it powered during the
operation. You can check `bot.observed_block_state(position)` for
`minecraft:hopper` with `properties["toggle_bit"] == 1`. A known unpowered
hopper raises `RuntimeError` and an unknown state returns `unobserved`.
If the observed block, power, or window changes before a step is sent,
the result is `window_changed` and keeps any earlier confirmed steps.

## Use a workstation

Range transfers apply to the storage layouts above. For a workstation, read
the observed slots and use the operations listed for that window.

| Server window | Public slots and operations |
| --- | --- |
| Furnace, smoker, or blast furnace | Use exact-slot `put_into_container()` and `take_from_container()`: `0` is ingredient, `1` fuel, and `2` the result. Take the result rather than placing into that slot. |
| Brewing stand | Put the ingredient in `0`, bottles in `1` through `3`, and fuel in `4` with `put_into_container()`. Use `take_from_container()` to retrieve bottles from `1` through `3`. |
| Anvil | Use `put_into_container()` for input `1` and material `2`. These are EndPilot's logical slots; the window's content packet lists the inputs at `0` and `1`. Call `apply_anvil()` with a confirmed empty main inventory slot as the destination. |

Check the matching server verdict for a slot move. For ongoing processing,
read `bot.furnace_progress` or `bot.brewing_progress` separately. To wait for a
result, call `await bot.wait_for_container_item(2, item_id, count=amount)`
while the furnace is open. The wait returns the observed stack once its item ID
matches and the count is sufficient. It ends on timeout or replacement of the
original window, including a new window reusing its ID. This wait does not move
or reserve the stack. The facade exposes the same wait through
`Bot.inventory.wait_for_container_item()`.

For a sequence of requests, bind a monotonic deadline to the current
connection. The personal inventory context confirms the exact close, including
when the window ID could be reused by a replacement.

```python
import time
from endpilot.interaction import InteractionDeadline, OwnedWindow

budget = InteractionDeadline(time.monotonic() + 10, RuntimeError, client)
async with OwnedWindow.personal(client, budget) as owner:
    await client.refresh_personal_inventory(timeout=budget.remaining())
    owner.require_current()
    slots = dict(client.inventory_slots)
```

If the body raises, cleanup is bounded and the original error propagates.
A close without a confirmed response requires inspection. Cleanup only retries
an interrupted close when the SDK can establish that it was never sent.

For one exact batch in an already open, observed empty ordinary furnace, use
`endpilot.furnace.smelt_furnace_batch`. Supply the exact window returned by
`open_container()`, the three item IDs, input and fuel counts, and a
`time.monotonic()` deadline. The helper waits for the requested output and
returns the server's take reply. The caller owns the window close.

The optional `on_event(kind, value)` callback receives native replies for
`put_raw`, `put_fuel`, and `take`, plus slot and progress observations.
A refusal from `continue_if`, an exception, or cancellation can leave earlier
transfers in effect. Use the replies and current slot observations before
retrying.

See the item
reference for [crafting grids](#craft-from-the-observed-recipe-book),
[enchanting](#observe-enchanting-choices), and
[anvil previews](#preview-anvil-costs). For villager
exchanges, use `open_trade()` and the current server quote with
`execute_trade()` or `trade_many()`. For supported native economy quotes,
`trade_many()` uses the payable count advertised by the server, including
a discounted first ingredient such as a Hero of the Village quote.
It prefers a compatible output stack, then an observed empty slot. With a
full bag, it can reuse a source slot that the current payment fully empties.
The matching staging receipts and the observed empty slot are required before
it sends the exchange.

For a visible `minecraft:villager_v2`, match `TradeOffers.trader_unique_id`
to an `entity_id` in `bot.observed_entities` to read the villager's latest
`trade_tier` and `trade_experience` metadata. Each field is `None` until
observed for that actor instance. `TradeOffers.trader_tier` describes the
window's last server quote. The actor can level up while that quote still
reports the earlier tier. Use the server verdict to confirm an exchange.

### Trade with a villager from MCP scripts

In a script started with `python_repl`, find the trader in
`bot.observed_entities` and call `await bot.open_trade(trader.runtime_id)`.
Read the latest window quote from `bot.trade_offers`. It is `None` when
there is no current quote. Select an offer from `bot.trade_offers.offers` and use its `recipe_net_id` with
`await bot.trade_many(recipe_net_id, count)`.

The result's `confirmed_count` counts completed exchanges. Check
`stop_reason` for an early stop and `requests` for the ordered stages and
exchanges, their request IDs, and their verdicts. A request ID can be assigned
before submission. A `not_sent` step was blocked before sending, while an
`unconfirmed` step may still receive a verdict. Inspect `bot.inventory_slots`
for observed stock.
When the SDK attaches progress to a timeout or local cancellation, read
`error.trade_progress`. If uncaught, it is reported in
`python_status.error.attributes.trade_progress`. Close the window with
`await bot.close_container()`.

## Choose ranges and interpret partial results

- With `direction="take"`, the source range is in the open container and
  the destination range is in the player's main inventory. With
  `direction="put"`, supply those ranges in the opposite order.
- Use forward, half-open ranges within the observed window's slots.
  Ordinary single chests, barrels, and chest minecarts use `range(27)`.
  Hopper minecarts use `range(5)`.
  A double chest uses its server-reported 54-slot order. Main inventory
  slots are in `range(36)`. For `transfer_inventory_range()`, use two
  non-overlapping main inventory ranges. Open the player inventory screen,
  or in protocol 2225 survival keep an observed ordinary single chest open
  after its 27 slots arrive.
- Use `transfer_container_range()` to move items within the open window
  of a 27-slot ordinary chest, trapped chest, barrel, vanilla shulker box,
  personal ender chest, or a 54-slot ordinary double chest with two
  non-overlapping ranges.
  For example, `await transfer_container_range(bot, item="minecraft:paper",
  count=6, source_slots=range(20, 22), destination_slots=range(2, 4))`
  fills compatible stacks first, then uses observed empty container slots.
  For an ordinary double chest, observe both halves and their pairing before
  opening the window. Use its 54-slot order even when opening from the other
  half. Reopen the window after an observed split or replacement.
  For an ender chest, observe the block before opening and wait for the
  complete 27-slot contents. Within one connection, ender chests at
  different positions or in different dimensions open the same personal
  slots. Reopen the window after an observed block replacement.
- Use the exact registered item name. The range helpers accept an optional
  synchronous `match` that sees immutable `HeldItemStack` observations
  with fields such as `aux_value` and `user_data_buffer`. Keep the
  predicate free of side effects because it can run again before each step.
- `confirmed_count` sums quantities confirmed at both ends of each request.
  Check `stop_reason` and `steps` even when some items moved. For example,
  `destination_full` can follow successful steps when the remaining items
  do not fit. Predicate errors, wait failures, and cancellation can carry
  `transfer_progress` on the original exception. This snapshot does not change
  if a late reply updates the slots.
- After a timeout or cancellation, a step without a `request_id` never went
  out. An ID with no `verdict` means the request may still be sent or receive a
  reply, not that the server received it. `verdict="SUCCESS"` with
  `confirmed=None` means the server accepted the request but the available
  slot evidence cannot establish how many items moved.
- Before retrying an unsettled step, check `bot.session_end`, the active
  `bot.open_window`, and the latest `bot.inventory_slots` and
  `bot.container_slots`; do not blindly replay the original count.
  If necessary, watch for fresh observations with
  `subscribe_inventory_changes()` or `subscribe_container_slot_changes()`.
  For packet-level diagnostics, subscribe before the transfer with
  `bot.packets.subscribe_raw()` and match the decoded
  `ItemStackResponsePacket` by the step's request ID in that session.

To walk to a block and choose the interaction face before opening the
container, see [Navigate to a furnace](../tutorials/navigation.md#interact-from-a-navigation-stance).

## Swap occupied slots in a chest or chest minecart

On protocol 2225, observe the ordinary chest before opening it and use
`await bot.wait_for_container_slots()` to wait for all 27 single chest slots
or all 54 slots of a double chest with both halves verified.
Both endpoints need observed, occupied stacks with valid, distinct stack
network IDs. Use different item types for a general swap.

- `await bot.swap_container_items(3, 20)` swaps two chest slots. For a double
  chest, `await bot.swap_container_items(12, 40)` swaps slots across the two
  halves. Opening either half uses the same slot ordering.
- `await bot.swap_container_items(12, 12, other_area="inventory")` swaps chest
  slot 12 with main inventory slot 12 in a single chest. In a verified double
  chest, `await bot.swap_container_items(31, 31, other_area="inventory")`
  swaps chest slot 31 with main inventory slot 31.
- Use `other_area="inventory"` to exchange with an observed single trapped
  chest after receiving all 27 slots, or a verified double trapped chest after
  receiving all 54 slots. Both halves of a double trapped chest use the same
  server slot ordering.
- Main inventory can exchange two plain iron pickaxes or two plain diamond
  shovels with an ordinary single chest or barrel when the two tools have
  different observed damage. A single trapped chest supports this exchange
  for plain iron pickaxes. Each stack must contain one tool, and both slot
  corrections must confirm the exchanged damage values.
- Open an observed chest minecart with `open_entity_container()` and wait
  for its 27 slots. `await bot.swap_container_items(0, 26)` swaps two slots
  in that same minecart window. `await bot.swap_container_items(26, 26,
  other_area="inventory")` swaps minecart slot 26 with main inventory slot 26.
- Open an observed hopper minecart with `open_entity_container()` and wait
  for all 5 slots. `await bot.swap_container_items(4, 4,
  other_area="inventory")` swaps hopper minecart slot 4 with main inventory
  slot 4.
- In an observed barrel, vanilla shulker box or personal ender chest, wait
  for all 27 slots. `await bot.swap_container_items(13, 13,
  other_area="inventory")` exchanges the storage slot with main inventory.
  The ender chest slot belongs to the current player.

The call sends one whole-stack exchange and returns the matching BDS verdict.
The SDK publishes exchanged slot descriptions when both corrections corroborate
the original stacks in their new slots. Check `bot.container_slots` and, for
a mixed exchange, `bot.inventory_slots`. If the verdict is rejected or lacks
the required evidence, wait for fresh descriptions of affected slots before
retrying. A timeout or cancellation after submission can still be followed by
a server verdict.

## Move items through the cursor

With a protocol 2225 crafting table, ordinary chest or personal inventory window open, call
`await bot.take_inventory_to_cursor(12)` to pick up the entire observed stack
in main inventory slot 12. The current window must have reported an empty
cursor, and the source needs a known stack network ID.

Pass `half=True` to take half the observed stack, rounded up. For example,
`await bot.take_inventory_to_cursor(12, half=True)` takes 3 items from a stack
of 5. Use `await bot.place_one_from_cursor(14)` to place one item from the
cursor into that main inventory slot. It accepts an observed empty slot or a
compatible stack with room. A full or incompatible slot reports
`destination_full`, and an observed empty source reports `source_exhausted`.
In protocol 2225 survival, these main inventory actions also work with a current
ordinary brewing stand, furnace, smoker or blast furnace once the server has
reported all of its slots and the cursor in that window.

In an ordinary chest, call `await bot.take_container_to_cursor(12, half=True)`
to take half from chest slot 12. Omitting `half` takes the entire stack. Call
`await bot.place_one_from_cursor(14, destination_area="container")` to place
one item in chest slot 14. Chest actions require the current window's complete
27-slot single chest or verified 54-slot double chest layout. Either half
opens a verified double chest with the same slot ordering.

In a current ordinary brewing stand in survival, `place_one_from_cursor`
also accepts `destination_area="container"` with slot 0 for nether wart or
slot 4 for blaze powder. The window needs all five slots and a current cursor
description. The destination must be empty or hold a compatible stack with room.

Call `await bot.return_cursor_to_inventory(range(13, 15))` to place the cursor
stack in main inventory slots 13 and 14, or call
`await bot.return_cursor_to_container(range(13, 15))` for chest slots 13 and 14.
Both calls fill available compatible stacks first, then use available observed
empty slots in the range. They skip slots with submitted item-stack requests
and stop when authorized space runs out. Each call returns a
`RangeTransferResult` with its own confirmed count and step records. Check
`stop_reason` and the confirmed count before continuing. A timeout or
cancellation carries `error.transfer_progress`. A step with a request ID and no
verdict may still complete in the same window.

The same survival workstations also accept `return_cursor_to_inventory`.
For example, after taking iron ingots from the furnace result onto the cursor,
return them to a main inventory range while the furnace is open. If the
authorized slots fill up, the result reports `destination_full` and the
remaining items stay on the cursor.

After rejection or an incomplete receipt, wait for a fresh full cursor report
in the current window before retrying. A main inventory or chest slot left
unconfirmed also needs a fresh description or a matching correction.
When a complete success receipt contradicts a slot report that repeats its
pre-request description, get a fresh report for that slot before writing again.
Closing or replacing the window, changing its chest layout, changing dimensions,
or ending the connection invalidates cursor state for writes.
`bot.last_cursor_observation` retains the latest historical report during the
connection and can still show a previously confirmed quantity.

In MCP scripts, open the crafting table or chest with `await bot.open_container(position)`.
For a chest, use `await bot.wait_for_container_slots()` to read its slot snapshot.
The script Client exposes the cursor actions above for the main inventory and chest,
including `destination_area="container"` on `place_one_from_cursor`. Read
`bot.inventory_slots`, `bot.container_slots`, and the read-only
`bot.last_cursor_observation`. Check each action's `confirmed_count`
and step records to see what moved. A cursor report can outlive the window.
The SDK checks the current window and slots before every write. The same
[`transfer_progress` rules](#move-ranges-from-mcp-scripts) apply to timeouts
and local cancellation. Close with `await bot.close_container()` when done.

### Refresh a personal inventory window

In Python or an MCP script, open your personal inventory with
`await bot.open_inventory_screen()`. The server can open it without describing
the cursor. Call `await bot.refresh_personal_inventory(timeout=15)` in the
open personal inventory or workbench on an [ordinary action protocol](compatibility.md) to request inventory
content without moving items. It returns `None` after receiving all 36 main
inventory slots and a complete cursor description after submission in that
window. At a workbench, the UI report must also describe all nine input
slots. The main inventory and UI reports can arrive in either order,
alongside other normal inventory updates.

Only one refresh can be pending for the window. A close request, another
window, a dimension change, or disconnection ends the wait. The timeout covers
submission and receiving both reports. Refresh again when you need fresh
reports after opening a new window.

Once the relevant slots and cursor are observed, the personal window supports
`take_inventory_to_cursor`, `place_one_from_cursor`,
`swap_cursor_with_inventory`, and `return_cursor_to_inventory`.

### Drop an observed cursor item

Use `await bot.drop_cursor_item()` to drop one item from the cursor, or pass
`whole_stack=True` to drop the entire observed stack. In protocol 2225 survival,
open your personal inventory or an observed ordinary single or paired double
chest. A confirmed empty cursor returns `None` and sends no
request. A submitted drop returns the matching item-stack verdict, including
a rejection. Use entity observations to confirm that the dropped item is
visible in the world.

### Organize window slots

With a personal inventory open on an ordinary survival protocol, use
`await client.move_inventory_stack(12, 2)` or `await bot.inventory.move_stack(12, 2)`
to move the entire stack into an empty slot. An occupied destination returns
`destination_occupied` without sending a request, even for compatible stacks.
Check `result.stop_reason == "complete"` before using the destination.
A partial correction stays in `result.steps`. Reconcile it before another move.

Outside 2225, ordinary survival protocols support `quick_move_window_slot` for the main inventory
in a current personal inventory window in survival. Transfers move between
the hotbar and slots 9–35, filling confirmed compatible stacks (known
capacity only) before confirmed empty slots. The current source, window,
game mode and matching server corrections remain required. Other
organization operations and storage/workstation windows retain their
protocol 2225 scope.


In protocol 2225 survival, use `await bot.quick_move_window_slot(3, area="container")`
to move one observed stack from storage to main inventory. With `area="inventory"`,
the move goes into storage. In the personal inventory it goes between hotbar
slots 0–8 and main slots 9–35. It fills compatible stacks before empty slots,
each in ascending order. The current cursor is untouched.

Use `await bot.swap_window_slot_with_hotbar(3, 0, area="container")` to exchange
storage slot 3 with hotbar slot 0. If one is empty, the occupied stack moves
into it. An exchange between two occupied storage and hotbar slots follows the
storage swap rules. The return value is the matched server verdict or `None`
for an observed no-op.

Quick move and hotbar swap support an open personal inventory, observed single
or verified double chests, barrels, vanilla shulker boxes and personal ender
chests. Crafting inputs, equipment and workstation slots use their dedicated
operations.

With an occupied cursor, `await bot.distribute_cursor([10, 12, 14], mode="one")`
places one item into each eligible slot in order as long as items remain.
`mode="even"` divides the cursor count by the number of eligible slots, rounds
down, and caps each share at the slot's available capacity. Remainders and
amounts that do not fit stay on the cursor. Ordered selections require distinct
observed slots and a known stack limit for the cursor item.

`await bot.collect_to_cursor([10, 12, 14])` adds exactly matching items to an
occupied cursor up to the item's stack limit. The item ID, aux value, block
runtime ID and item-data bytes must match. A missing descriptor for a potential
match stops the operation with `unobserved`. Distribution and collect support
main inventory in a personal inventory, workbench or observed ordinary chest,
and `area="container"` for the slots in an observed ordinary chest.

Quick move, distribution and collect return `RangeTransferResult`. For
distribution and collect, `requested` is the total quantity planned for the
selected slots. `confirmed_count` sums the matched and corroborated moves.
A confirmed move preserves the stack identity of an occupied destination and
any remainder at the source. An unexpected stack identity requires a fresh
slot description before another write.
A later rejection, slot change or window change preserves earlier confirmed
steps. A wait error carries `transfer_progress` on the exception. Request
verdicts and stack count corrections can arrive before a full item description.

### Click one observed slot

Ordinary survival protocols support **main inventory** left/right clicks in
a current personal inventory window in survival (`area="inventory"`). Open
and refresh the window first; both the cursor and selected slot must have
current, confirmed descriptions. Compatible merges use the pinned capacity
for the live, verified vanilla registry. Unknown/custom capacities are not
guessed. Other areas and window types retain the protocol 2225 restrictions.


Use `await bot.click_window_slot(12)` to left-click a main inventory slot in
an open protocol 2225 personal inventory, crafting table or ordinary chest.
Use `button="right"` for a right-click. In a current ordinary brewing stand,
furnace, smoker or blast furnace in protocol 2225 survival, main inventory
clicks take or place a stack with the left button and take half rounded up or
place one with the right button. Either button also swaps the entire stacks
when the cursor and the observed main inventory slot hold different item types.
For example, in a brewing stand or blast furnace, use
`await bot.click_window_slot(13, area="inventory", button="right")` to swap
the two stacks, then left-click the same slot to swap them back. Ordinary
placement needs an empty slot or a compatible stack.

In an observed single or paired double chest, pass `area="container"` to click
a chest slot. The chest layout and both participating slots need current
server observations.

In survival, use `await bot.click_window_slot(1, area="container")` for the
fuel slot of an observed ordinary furnace, smoker or blast furnace. The
protocol 2225 window type must match the observed block, and the window needs
all three slots and a cursor description received since it opened. The same
window remains eligible when the bound furnace lights or goes out. With an
empty cursor, left-click takes the full stack and right-click takes half
rounded up. With an occupied cursor,
left-click places up to the available capacity and right-click places one.
With two occupied stacks,
the item and its metadata must match. An empty fuel slot with an empty
cursor or a compatible full stack is a no-op. The server decides whether an
item can be used as fuel. The matching verdict, including a rejection, is
returned to the caller.

Use `await bot.click_window_slot(0, area="container")` for the input slot.
With an empty cursor, take the whole stack with a left-click or half rounded
up with a right-click. With an item on the
cursor, left-click to place the whole stack into an empty slot or compatible
stack with enough room, and right-click to place one. Compatible stacks
must match in item and metadata. An occupied incompatible input or a
left-click that would only fit part of the held stack fails before sending a
request. A compatible full input is a no-op. Items placed in a smoker or
blast furnace must have a known vanilla recipe for that station. An ordinary
furnace can accept an input item without having a recipe for it, as with paper.
The server reports the click outcome and any subsequent smelting updates. Use
`await bot.return_cursor_to_inventory(range(12, 13))` to return the cursor
stack to the specified main inventory slots while the furnace remains open.

Use `await bot.click_window_slot(2, area="container")` to left-click the result
slot with an observed empty cursor and take the whole stack. In a current
ordinary furnace, add `button="right"` to take half of the observed result
stack, rounded up. An empty result slot with an empty cursor returns `None`.
The server determines any experience awarded for taking a result.

Use `await bot.click_window_slot(1, area="container")` to left-click a bottle
slot (1–3) in a current protocol 2225 brewing stand in survival. The take
moves one observed bottle onto an empty cursor. The window needs the observed
vanilla block, all five slots and a cursor description received since it
opened. A confirmed empty bottle slot returns `None` without a request. A
submitted take returns the matching server verdict, including a rejection.

In the same brewing stand window, use
`await bot.click_window_slot(0, area="container", button="right")` to place one
observed nether wart from the cursor into slot 0. Use slot 4 for blaze powder.
Right-click accepts an empty destination or a compatible stack with room.
Left-click merges the entire cursor stack into a compatible destination stack
with enough room. A submitted click returns the matching item-stack verdict.

In your own protocol 2225 survival inventory, use
`await bot.click_window_slot(28, area="crafting")` to click the personal
2×2 crafting input grid. The native input slots are 28–31. At an open
workbench in survival, use the same area with native slots 32–40 for the
3×3 grid. Use
[`refresh_personal_inventory`](#refresh-a-personal-inventory-window) to
obtain current grid and cursor descriptions, including after closing and
reopening a workbench. These clicks move ingredients between the selected
input cell and the cursor.

`bot.crafting_slots` returns an independent dictionary of the last observed
input stacks in the current window. Each value is an immutable `HeldItemStack`.
A count-zero stack is an observed empty input. Missing indices have no
observation. The property returns `None` when there is no supported open
window or no input observation. It leaves out the cursor and crafting result.

Use `bot.subscribe_crafting_slot_changes(callback, slot=28)` to observe future
changes to that input, or omit `slot` for all inputs in the current window.
The callback receives `ContainerSlotChange` with the window, native slot, and
immutable `before` and `after` snapshots. Closing or replacing the window
ends its subscriptions. The snapshots retain observations through pending
writes. Use `client.confirmed_crafting_slots` for the currently usable inputs.
Unknown and unconfirmed cells are absent, including cells with ambiguous
transfer results. An empty dictionary does not establish an empty grid.

Use `await bot.click_window_slot(0, area="armor")` in your own open protocol
2225 survival inventory. Slots `0`, `1`, `2` and `3` select head, chest, legs
and feet. The armor slot and cursor need current server descriptions in the
same window. Either button takes or places one piece of ordinary armor.
Clicking an occupied slot with a different armor item for the same body slot
swaps the two items. A piece for another body slot fails before sending a
request. Refresh the personal inventory to get current descriptions.

Either button also moves a single elytra between the cursor and chest slot
`1`, or a single carved pumpkin between the cursor and head slot `0`. The
destination must be observed empty in the same survival inventory window.

Use `await bot.click_window_slot(0, area="offhand")` in your own open
protocol 2225 survival inventory. Slot `0` selects the offhand. The click
uses the observed offhand and the current window's cursor, so it can move
items when the main inventory is full. Both buttons follow the stack
behavior below. The server decides which items fit and can return
`CANNOT_PLACE_ITEM`. Offhand clicks share the offhand slot with
`equip_offhand` and `unequip_offhand`.

An empty cursor picks up the entire stack with a left-click, or half rounded
up with a right-click. An occupied cursor left-click fills a compatible slot
up to its stack limit, or places the entire stack in an empty slot. A
right-click places one item. In the main inventory or an ordinary chest,
either button swaps entire stacks with different item types or different
custom names on otherwise identical name-only descriptions. In a crafting
grid, armor slot or the offhand, exchange requires different item IDs. Compatible stacks
have matching item IDs, auxiliary values, block runtime IDs and serialized
item data.

The call returns `None` for two observed empty slots or a compatible full slot.
Each other supported click submits a single request and returns its matching
server verdict. Unknown slots and item data differences that cannot establish
compatibility raise before submission. In MCP scripts, read `reply.result.name` and
`reply.client_request_id.raw_id` for a submitted click. For personal inventory,
use [`refresh_personal_inventory`](#refresh-a-personal-inventory-window) when
fresh observations are needed.

### Swap a cursor stack with main inventory

With an observed protocol 2225 crafting table or personal inventory window open,
call `await bot.swap_cursor_with_inventory(11)` in Python or an MCP script to
swap the whole cursor stack with main inventory slot 11. In survival, this also
works with a current ordinary brewing stand, furnace, smoker or blast furnace
after all workstation slots have been observed. Both slots must have confirmed,
occupied stacks of different item types with distinct stack network IDs.

The call returns the matching BDS item-stack verdict. The SDK updates the
two descriptions when both corrections confirm the exchanged quantities and
stack IDs, subject to newer slot observations. After a rejection or an
incomplete receipt, each slot still awaiting confirmation needs a fresh
description. A submitted request can still settle in the same window
after timeout or cancellation. `bot.last_cursor_observation` continues to show
the latest server report, which can contain a count and ID without an item
description.

An MCP script reads the verdict through `reply.result.name` and
`reply.client_request_id.raw_id`. Read `bot.inventory_slots[11]` and
`bot.last_cursor_observation` to inspect the latest state.

## Move horse equipment

Stand near a tamed horse while holding sneak with an empty hand. Open it
with `await bot.open_entity_container(horse.runtime_id)` and wait for the
two reported equipment slots with `await bot.wait_for_container_slots()`.
Slot `0` holds the saddle and slot `1` holds horse armor. For example, use
`await bot.take_from_container(1, player_slot, 1)` to remove the armor into
a confirmed empty main inventory slot (`0`–`35`), or
`await bot.put_into_container(player_slot, 1, 1)` to equip it in an observed
empty armor slot. Check the returned server verdict before making another move.

The server must identify the source stack by its network ID and register its
item as `minecraft:saddle` for slot `0` or as leather, iron, golden, diamond,
copper, or netherite horse armor for slot `1`. Equipment moves use the
single-item calls. Horse windows that arrive outside a matching
`open_entity_container` call support observation only.

## Move donkey and mule equipment and storage

Stand near a tamed donkey or mule on foot with an empty main hand and submit
`await bot.set_sneaking(True)`. Call `await bot.open_entity_container(animal.runtime_id)`
and wait for `await bot.wait_for_container_slots()`. The server reports both
animals' equipment as a `HORSE` window. The full contents have only the saddle
slot `0` for an animal without a chest, or the saddle slot and storage slots
`1`–`15` for an animal with a chest. Wait for the current window's full snapshot each
time it opens.

With either complete layout, move a single registered saddle from an observed
main inventory slot into the declared empty saddle slot with
`await bot.put_into_container(player_slot, 0)`. Use
`await bot.take_from_container(0, player_slot)` to remove it into a confirmed
empty main inventory slot. The matching server verdict can arrive before the
server reports the animal's saddle flag. Range transfers cover only cargo
slots `1`–`15`.

For a chested donkey or mule, request up to the observed source count with
`await bot.take_from_container(cargo_slot, player_slot, count)` or
`await bot.put_into_container(player_slot, cargo_slot, count)`. Cargo slots
are `1`–`15`, and the other endpoint is a main inventory slot (`0`–`35`).
Both slots must be observed. The destination can be empty or contain the same
item type. The server decides whether the stacks can merge, including stacks
with custom names, and can move fewer items when capacity is limited. Both
calls return the matching server verdict. Check its two slot counts for the
actual move.

Use `transfer_container_range()` to move items between two disjoint cargo
ranges in the same complete 16-slot donkey or mule window.

When the server reports a chest state that conflicts with the open layout,
the current window becomes read-only. Reopen it and wait for complete contents
before moving items again. Repeated unchested reports leave an open one-slot
equipment window available for saddle transfers.

Use `await bot.close_container()` to wait for the server to confirm closure.

## Move llama carpet and cargo

For an observed adult, tamed llama, stand on foot, leave the main hand empty
and call `await bot.set_sneaking(True)`. Open its equipment window with
`await bot.open_entity_container(llama.runtime_id)`, then call
`await bot.wait_for_container_slots()` for the server's full contents.
Slot `0` holds the carpet. A llama without a chest reports one slot. A
llama with a chest reports that slot followed by three cargo slots per
observed strength level.

Use `await bot.put_into_container(player_slot, 0)` to equip one of the
sixteen ordinary carpet colors in the declared, empty decor slot. Use
`await bot.take_from_container(0, player_slot)` to return the carpet to an
observed empty main inventory slot. Both calls return the matching server
verdict.

On protocol 2225, a chested llama with a complete observed layout also
supports `take_from_container(cargo_slot, player_slot, amount)` and
`put_into_container(player_slot, cargo_slot, amount)` at slots `1` through
the last reported slot. Use an observed empty destination or one with the
same item type. The server decides how many items it can move. Use
`transfer_container_range()` to move items between two disjoint ranges of
that llama's cargo in the same window. If the reported llama state or the
window layout changes, open a fresh window before transferring.

## Observe your equipment changes

Use `bot.subscribe_equipment_slot_changes(callback, slot="head")` to observe
future changes during the joined session. Choose `head`, `chest`, `legs`,
`feet` or `offhand`. Omit `slot` to watch all five slots. The returned
function unsubscribes and can be called repeatedly.

Each immutable `EquipmentSlotChange` includes `slot`, `before` and `after`.
The two values are `HeldItemStack` snapshots or `None` for an unknown slot.
A server-described empty slot has an item ID and count of zero. The callback
runs synchronously after the whole update has been applied. Read the updated
`bot.armor_slots` and `bot.offhand_item` in the callback. A transaction reports
at most one change per slot, even if it updates that slot several times.
Changes in the network stack ID or item data are observable. A matching
verdict reports a change when the SDK can apply a definite stack description.
Local uncertainty leaves the last accepted description available for comparing
future changes. This subscription ends with the session.

## Equip armor

Open the personal inventory before moving armor: BDS validates the source
slot against the open window and rejects the request with
`FAILED_TO_VALIDATE_SRC_SLOT` when no window is open. The SDK raises before
sending instead.

```python
await bot.open_inventory_screen()
await bot.refresh_personal_inventory()
verdict = await bot.equip_armor(9, 0)
print(verdict.result.name)
await bot.close_container()
```

Armor slot `0` is the head, then chest, legs and feet. The source is a main
inventory slot (`0`–`35`). `click_window_slot(0, area="armor")` offers the
cursor-based alternative described above.

## Unequip armor

Use the numeric armor slot (`0`–`3`) or its name (`head`, `chest`, `legs`,
`feet`, in that order). With the destination omitted, the bot moves the
observed armor into the first confirmed empty main inventory slot (`0`–`35`).

```python
verdict = await bot.unequip_armor("head")
print(verdict.result.name)
```

The call returns the matching server item-stack verdict. Read
`bot.armor_slots` and `bot.inventory_slots` for the resulting observations.
Automatic selection raises `RuntimeError` with `the main inventory is full`
when all 36 slots are confirmed occupied, or `no empty main inventory slot is
confirmed` when the available observations cannot establish an empty slot.
In both cases the armor stays equipped and the bot sends no request. For a
specific target, use `await bot.unequip_armor("head", destination_slot=12)`.
If slot 12 is occupied, the request asks the server to swap the two stacks.
While an automatic unequip awaits its verdict, an explicit armor action
that uses either of its slots raises `RuntimeError` before sending.

## Configure the recipe catalog

Use `Client(builtin_handlers={"recipe_catalog": True})` to read the server's
recipe catalog, including with `inventory_enabled=False`. The catalog is
enabled by default. Set `recipe_catalog` to `False` or `None` to disable it.

A synchronous factory receives `(packets, startup)` before the initial spawn
callback. `startup` is a tuple of raw `CraftingDataPacket` and
`UnlockedRecipesPacket` announcements in their received order. The factory
can consume the tuple and subscribe on the borrowed `PacketConnection` for
later announcements. It returns a fresh `RecipeCatalogHandler` with a
synchronous `close()` that releases its own subscriptions. Client closes the
returned handler during session teardown. The protocol and `RecipeCatalogFactory`
type are available in `endpilot.recipes`.

With the catalog disabled or supplied by a factory, the SDK's recipe queries,
wait and recipe-ID crafting methods raise `RuntimeError("recipe catalog is disabled")`
after joining. A custom handler manages its own catalog. With inventory
enabled, you can still observe, stage and return ingredients in the crafting
grid and refresh the player inventory. `limited_crafting` and
`set_recipe_book_settings()` remain available.

## Craft from the observed recipe book

Use `await bot.wait_for_recipes()` to read the recipes advertised by the
server. With the player inventory screen open, call
`await bot.craft_recipe_auto(recipe.net_id, destination_slot, times=1)`
for a recipe that fits that screen. The destination is a main inventory
slot with room for the output. The call returns the server's item-stack
verdict. Check the verdict and the observed destination stack.

For one result, EndPilot rechecks the window, recipe and every ingredient
and output slot at the packet writer. A pickup that changes a touched
slot before submission can raise `RuntimeError` without sending a request.
Recheck the live inventory before planning another craft. A delayed
response cannot clear a different stack that appeared after the write.

For automatic multi-result crafting on ordinary survival protocols, the SDK needs
all four slots of the personal crafting grid observed empty and one distinct,
confirmed empty main inventory slot per result. Supply slots in the order
of `recipe.results`. This form
crafts once. For a honey bottle carried in the main inventory, the following
call requests sugar in slot 9 and a glass bottle in slot 10.

```python
verdict = await bot.craft_recipe_auto(
    "minecraft:honey_bottle_to_sugar", 9, additional_destination_slots=(10,),
)
```

When several recipes produce the same item, use `bot.recipes_for` to find
ones that match your inventory. For example, `bot.recipes_for("bed", 7)`
finds recipes for a gray bed using the input colors you actually carry.
The query uses confirmed main inventory stacks. After a drop-key prediction,
the affected slot is skipped until the server describes it again. Other
confirmed stacks remain available.

For [verified vanilla recipe tags](block-data.md), automatic crafting
can assign different matching materials to the same tag. For example,
planks of multiple wood types can contribute to a crafting table.
An unknown tag or an inventory that cannot supply the requested ingredients
raises before sending an item request.
[Recipe-book example](../../examples/craft_recipe.py)

Pass `grid_size=2` to query personal-grid recipes even before opening
the inventory screen. With one honey bottle, the announced
`minecraft:honey_bottle_to_sugar` recipe matches
`bot.recipes_for("glass_bottle", min_result_count=1, grid_size=2)` since
it produces three sugar and one glass bottle. The same recipe needs two
honey bottles to satisfy a request for two glass bottles.

Use `bot.plan_recipe_delta(recipe_id, times=1)` to estimate the change
to your main inventory from the current announcement and observed
carried stacks. Pass the recipe's string ID or network ID. The call is
synchronous, sends no packets, and works with the inventory screen closed.

```python
plan = bot.plan_recipe_delta("minecraft:honey_bottle_to_sugar")
if plan is not None:
    for item in plan.delta:
        print(item.name or item.item_id, item.aux_value, item.count)
```

For manual grid staging, restrict the inputs by exact registry name.
For example, to keep oak planks in reserve while making bowls, use
`bot.plan_recipe_delta(recipe.net_id, allowed_items=("minecraft:birch_planks",))`.
The filter applies to every input and leaves the outputs unchanged.
An empty tuple permits no inputs. Omit it to consider all confirmed
materials. The filter cannot establish membership in an unknown recipe
tag. It neither reserves the items nor controls automatic crafting.

The immutable plan includes the recipe, requested craft count, and
`materials` grouped in `plan.recipe.ingredients` order. A group can
contain different compatible variants across multiple crafts. For each
craft, an ingredient position uses its full quantity from one variant.
`bot.recipes_for` uses the same confirmed materials and assignment rules. The
`delta` rows combine consumption and all announced outputs by numeric
item ID and aux value. Negative counts are consumed, positive counts are
produced, and zero rows show that consumption and production cancel.
An output name can be absent before the item registry identifies it.

`times` must be a positive integer. The call returns `None` if the
current catalog and observed inventory cannot establish a concrete plan.
An announced, locked recipe can still have a plan. Use the discovery and
crafting calls separately to check access, grid size, and the server's
verdict. The plan describes one compatible material assignment. Manual
staging can use another assignment, and available output space depends on
the actual crafting action.

To craft multiple results from a manually staged personal or workbench grid,
call `bot.craft_recipe_grid` once with one distinct confirmed empty main
inventory slot per announced result, in recipe order. After staging the
honey bottle in personal grid slot 28, the following call sends the
sugar to slot 9 and the glass bottle to slot 10 if the server accepts
the request and both slots are confirmed empty.

```python
verdict = await bot.craft_recipe_grid(
    "minecraft:honey_bottle_to_sugar", 9, additional_destination_slots=(10,),
)
```

To craft one result stack directly to the cursor in Survival, open
the personal inventory or a workbench and stage the announced ingredients in
the active grid. If the grid or cursor is unknown, call
`await bot.refresh_personal_inventory()` while the same window is open. For
example, with an oak log staged in personal grid slot 28 or workbench slot 32:

```python
verdict = await bot.craft_recipe_grid_to_cursor("minecraft:oak_planks")
```

The call requires a confirmed grid matching an ordinary shaped or shapeless
recipe with one result. The cursor must be observed empty or hold a compatible
stack with known capacity for all items in the result. The call returns the
matching BDS verdict. A rejected or incomplete verdict can leave affected
slots awaiting fresh server observations.

To undo part of a manually staged grid without closing the screen, use
`await bot.return_crafting_ingredient(32, 9, amount=1)`. This returns one
item from workbench grid slot 32 to main inventory slot 9 if BDS accepts the
request. Use grid slots 28–31 in the personal inventory or 32–40 in a
workbench, and check the returned server verdict before continuing to craft.

### Query and craft recipes from MCP scripts

In a script started with `python_repl`, call `bot.recipes_all(output, grid_size=2)`
for catalog matches and `bot.recipes_for(output, grid_size=2)` for recipes
with observed materials and crafting access. Both queries return lists of
recipe snapshots. Use `bot.get_recipe(recipe_id)` to look up a snapshot by
its recipe string or numeric network ID. A missing recipe returns `None`.
Call `bot.plan_recipe_delta(recipe.net_id, times=1)` to
inspect the grouped `materials` and signed `delta`, or receive `None` when
the catalog and inventory cannot establish a plan. These queries send no
packets. A recipe's ingredients, results and shape are available by
attribute. A recipe result retains its catalog `name` alongside the
session registry's `item_name`.

With the personal inventory screen open, call
`await bot.craft_recipe_auto(recipe.net_id, destination_slot, times=1)`.
To craft manually, use `stage_crafting_ingredient` and
`return_crafting_ingredient` in the open personal inventory or workbench.
`bot.crafting_slots` maps integer input slots to item snapshots and is
`None` when there are no observed input slots for the active window.
Call `await bot.craft_recipe_grid(recipe.net_id, destination_slot)` for a
result in the inventory or `await bot.craft_recipe_grid_to_cursor(recipe.net_id)`
for a single result on the cursor.

For multiple results on protocol 2225, pass `additional_destination_slots`
as described above.
The response carries `reply.result.name` and
`reply.client_request_id.raw_id`. Inspect the verdict and read
`bot.inventory_slots` for the observed result.

### Verify a workbench craft

Use `WorkbenchGrid` with a Client and its open workbench when each input
cell takes one unit and the recipe produces a single stack. Choose the
recipe, materials and destination before submitting the craft. This example
assumes a three-by-three recipe with an empty center, eight units in slot 9
and an observed empty output slot 0.

```python
from endpilot import WorkbenchGrid

grid = WorkbenchGrid(client, window)
await grid.wait_empty()
for cell in (32, 33, 34, 35, 37, 38, 39, 40):
    await grid.stage(9, cell, material_id)
output = recipe.results[0]
reply = await grid.craft(recipe.net_id, 0, output.item_id, count=output.count)
```

Each write returns its server reply after the slot corrections agree with
the observed stacks. `WorkbenchError.reason` describes the failure and
`reply` holds the response when available. A successful server verdict alone
does not confirm the expected inventory change. After cancellation during
a write or an unconfirmed write, reconcile the inventory and window before
making another request. The helper never retries, returns ingredients, or
closes the window. The caller still owns [window cleanup](#close-an-owned-window).

The [workbench example](../../examples/craft_workbench.py) crafts one iron
block. Join within reach of an existing workbench with at least nine iron
ingots in one stack and an empty main-inventory slot. Supply the table
coordinates and select a reachable face if the top face is inaccessible.
For example, from the EndPilot checkout:

```sh
python -m examples.craft_workbench http://127.0.0.1:19132 --table 1 100 0 --face 1
```

## Observe enchanting choices

`bot.enchantment_seed_at_join` is the signed 32-bit seed reported when the bot joined
the active session, including zero and negative values. It returns `None`
outside an active session. The snapshot stays fixed if the server changes its
seed after enchanting.

Open a reachable enchanting table. Stage an enchantable item from the main
inventory, then wait for the server to confirm the move before requesting
choices. Slot `14` is the input and slot `15` is lapis.

```python
staged = await bot.stage_enchanting_item(source_slot, table_slot=14)
if staged.result.name == "SUCCESS":
    choices = await bot.wait_for_enchant_choices(timeout=15)
    for button, choice in enumerate(choices):
        if choice.cost > 0 and choice.net_id > 0:
            print(button, choice.cost, choice.name, choice.enchants)
```

`wait_for_enchant_choices()` returns usable choices already observed for
the current input or waits for the first usable list. The tuple preserves
server button order, including unavailable entries. At least one option has
a positive cost and positive network ID. Complete each input change through
its server verdict before starting another. A window change invalidates an
in-progress wait.

`bot.enchant_options` exposes the latest observed list, or `None` before a
list arrives. `wait_for_enchant_options()` can return an explicitly empty
list as `()`. Use the zero-based button index from the current choices
with `await bot.enchant(button)`. In server-confirmed Creative mode, stage
the item alone. The request leaves any staged lapis in place. Stage the
required lapis in other modes and when the mode is still unknown.
The SDK rechecks the observed mode, window, choices, and required inputs
before sending. Use the verdict and subsequent item observations to
confirm the result. The verdict can omit item metadata.

In a script started with `python_repl`, use the same staging, choice, and
selection calls, followed by `await bot.take_enchanting_item(14, destination_slot)`.
Use `bot.enchanting_slots[14]` for an observed input and
`bot.enchanting_slots[15]` for observed lapis. Action replies expose
`result.name` and `client_request_id.raw_id`. Read the slots again for
updated counts and metadata reported by the server.

## Upgrade equipment at a smithing table

In protocol 2225 Survival, open a smithing table and wait for its observed
slots. Use `put_into_container` to stage the diamond equipment in slot `0`,
netherite ingots in slot `1`, and upgrade templates in slot `2`.

Use `get_recipe` to look up the server-announced upgrade by recipe ID or
network ID. Then call `await bot.apply_smithing(recipe.recipe_id, destination)`
with an observed empty main inventory slot. Each successful application uses
one item from each input and places one upgraded item in the destination. Return
any remaining materials with `take_from_container` before closing the table.

The call returns the matching item-stack verdict, including BDS rejections.
On success, slot receipts confirm counts and network IDs. EndPilot uses the
staged equipment's item data to describe the upgrade when the destination receipt
corroborates it. A fresh inventory snapshot provides the server's full item data.
After an incomplete or contradictory receipt, a fresh slot observation is
required before another item-stack request can use the affected slot. After
submission, cancelling the wait leaves the server request pending and EndPilot
still applies its matching verdict. Armor trim recipes are available in the
recipe catalog.

Scripts started with `python_repl` can look up the recipe, stage the inputs
and call `apply_smithing` on `bot`. Read `reply.result.name`
and `reply.client_request_id.raw_id` for the verdict, then
`bot.inventory_slots[destination]` for the item observation.

## Preview anvil costs

Open an anvil in Survival on protocol 2225. Stage the item in slot `1` and
any material in slot `2` with `put_into_container`, then wait for the server's
verdicts. `bot.preview_anvil(new_name=None)` uses observed item metadata in
slot order for supported vanilla equipment, repairs and enchanted books.
An `AnvilPreview` gives the level cost as `level_cost` and the number of items
consumed from slot `2` as `material_count`.

The preview sends no packets and requires neither a known experience level
nor a destination slot. It returns `None` when an input slot or required item
metadata is unknown, the anvil operation falls outside the supported rules,
or the current window, protocol, or game mode is unsupported. If a successful
request leaves a slot unconfirmed, subsequent previews return `None` until
a new slot observation or a valid server correction confirms the slot.

Use the same `new_name` for the preview and `apply_anvil`, either `None` or a
nonempty string. For an unnamed diamond sword, supplying only `Diamond Sword`
returns `None`. The comparison uses the vanilla default label across login
locales. During a repair, omitting `new_name` can restore the default name and
add a level to the cost. Pass the exact existing custom name to preserve it.

Pass a positive `material_count` from the preview to `apply_anvil`. Omit
that argument for a rename with an empty material slot. The commit requires a
confirmed empty main inventory slot.

```python
preview = bot.preview_anvil()
if preview is not None and preview.material_count > 0:
    print(preview.level_cost)
    verdict = await bot.apply_anvil(destination_slot, material_count=preview.material_count)
    print(verdict.result.name)
```

BDS determines whether the operation succeeds, what it costs, and what items
remain. Use its verdict and subsequent inventory observations to confirm the
result.

Scripts started with `python_repl` can use `preview_anvil` and `apply_anvil`
as shown above. The apply reply exposes
`result.name` and
`client_request_id.raw_id`. Read `inventory_slots[destination_slot]` for
the resulting item observation.

## Read, edit and sign books

`bot.get_book(slot)` reads the latest observed writable or signed book in a main
inventory slot (`0`–`35`). A book snapshot includes its pages, title, author,
generation when present, and the original user data bytes. An unobserved slot
or a slot with a different item returns `None`.

`await bot.edit_book(slot, "add_page", 0, "First page")` submits a page operation.
The other operations are `replace_page`, `delete_page`, and `swap_pages`.
Page indexes start at zero. Pass `other_index` to `swap_pages`.
`await bot.sign_book(slot, "Tales", author="Pen Name")` submits a signing
request. The player name supplies the default book author. The author is book
metadata, and BDS owns the resulting title, author, and pages. Editing and
signing require an observed writable book in the selected slot.

Start `wait_for_book_update(slot)` before submitting when the caller needs
to observe an effect. It returns a changed book snapshot from that inventory
slot, or `None` when the book was removed. Updates to other slots and repeated
copies of the same book leave the wait pending. Compare the observed contents
to the expected result. A quiet or unchanged slot can cause `TimeoutError`.

## Use the creative inventory

`bot.game_mode` is the server-reported mode of this player. `bot.creative_catalog`
is the latest immutable catalog, or `None` before the server sends one. Each
entry has a creative `net_id`, a group index, and an item instance with its
numeric ID, registry name, count, aux value, block runtime ID, and original
user-data bytes. `entry.item.nbt` returns a fresh decoded dictionary.

After the server grants creative mode, open the player inventory screen. Main
inventory operations use slots 0–35, including hotbar slots 0–8.
Choose entries from the current catalog for each operation.

```python
catalog = bot.creative_catalog
if bot.game_mode is not None and bot.game_mode.name == "CREATIVE" and catalog:
    diamond = next(entry for entry in catalog.entries if entry.item.name == "minecraft:diamond")
    await bot.open_inventory_screen()
    try:
        verdict = await bot.take_creative_item(diamond, 0, amount=3)
        print(verdict.result.name, bot.inventory_slots.get(0))
    finally:
        await bot.close_container()
```

`take_creative_item()` and `destroy_creative_item()` return the server's
item-stack verdict. `clear_creative_slot()` destroys the observed stack and
returns `None` for a confirmed empty slot. A slot missing from `bot.inventory_slots`
is unknown. Single-slot creative operations require an observed slot.
`fill_creative_slot()` adjusts the selected slot to the requested count and
returns the ordered verdicts. A replacement can clear the existing stack
before requesting a different one. Check all returned verdicts and the final
observed slot. The server determines item stack limits and acceptance.

On protocol 2225, `await bot.take_creative_item_to_grid(entry, 28, amount=3)`
places a current creative catalog item directly in an observed empty slot of
the player's open 2×2 crafting grid. The grid uses native slots 28–31,
independent of the same-numbered main inventory slots. The item must have a
known stack limit and the amount must fit within it. The method returns the
matching item-stack verdict. If the server sends only a verdict, call
`refresh_personal_inventory()` to request complete slot observations before
using the newly staged stack in a grid operation.

Pass `replace=True` to destroy an observed occupied input and place the
catalog item in that slot in one request. The old stack needs a known
network ID. Check the matching verdict and refresh the grid before reusing
an uncertain slot, including after rejection, timeout, or cancellation.
Use `await bot.clear_creative_grid_slot(28)` to destroy only that input's
observed stack. It returns the matching verdict or `None` for a confirmed
empty input. Both actions require the current personal inventory window.

`await bot.equip_creative_armor(helmet, 0)` equips a current catalog item
directly in its observed empty armor slot, including with a full main
inventory. Use 0 for head, 1 for chest, 2 for legs, or 3 for feet. On
protocol 2225 the method accepts the supported vanilla player armor for the
selected slot, including elytra in the chest slot. For a confirmed empty
head slot, the current catalog also supports the standard carved pumpkin,
piglin head, skeleton skull, creeper head, wither skeleton skull, zombie
head, dragon head, and player head.

On protocol 2225, `await bot.equip_creative_armor(helmet, 0, replace=True)`
authorizes destruction of the single observed item in the target armor slot.
The new item comes from the catalog, including when it has the same name as
the old item. An observed empty slot takes the new item directly. A standard
headwear entry with `replace=True` can replace one fully observed vanilla
helmet or standard headwear stack in the head slot. The old stack must have
a confirmed network ID.

The method rechecks the inventory window, creative mode, catalog entry and
target stack before sending. It returns the matching server verdict. Check
`bot.armor_slots` for the resulting observation. Newer full server
descriptions take precedence. An incomplete replacement receipt can leave
the slot unknown until a new full description arrives. A second write to the
same armor slot is rejected while a creative equip for it is in flight.

In an MCP script, `await bot.equip_creative_armor_by_name("minecraft:iron_helmet", 0)`
selects the unique entry with that exact namespaced name from the host's current
catalog. A missing or ambiguous name or a duplicate catalog network ID prevents
submission. Pass `replace=True` to authorize the same occupied-slot replacement
as the SDK method. Use a finite timeout in seconds or `None` to wait without
a deadline. A zero or negative timeout is due immediately. Read
`verdict.result.name` and `verdict.client_request_id.raw_id`
for the matching server result, or `bot.armor_slots` for the observed equipment.

On protocol 2225, `await bot.clear_creative_armor_slot("head")` destroys
just the observed equipment in that slot, even when the main inventory is
full. Open the player's own creative inventory first. Use `head`, `chest`, `legs`, `feet`
or the corresponding numbers `0`–`3`. The method returns the matching
server verdict, or `None` when the slot is already confirmed empty.
Read `bot.armor_slots` for the server-observed result. A submitted clear
can leave its slot unknown until a fresh server description arrives.
If the call is interrupted, `creative_progress` records the prepared
request, its submission state, and any matched verdict.

On protocol 2225, `await bot.equip_creative_offhand(entry, amount=1)` equips
one plain shield or up to 64 ordinary arrows from the current creative
catalog. The player's own inventory window must be open, and the offhand
must be observed empty. The SDK sends one native request directly to the
offhand, even when the main inventory is full. The method returns the
matching server verdict. `bot.offhand_item` is unknown after submission
until a fresh full description arrives from the server. A late verdict can
invalidate a conflicting empty observation for that same window after a
timeout or cancellation. Replacing an occupied offhand requires a separate
removal step.

In an MCP script, use `await bot.equip_creative_offhand_by_name("minecraft:shield")`
or `await bot.equip_creative_offhand_by_name("minecraft:arrow", 16)`. The host
selects the unique plain entry with that exact name from the current catalog.
An unavailable entry, multiple plain entries, or a duplicate network ID for
the selected entry prevents submission. The script can read `verdict.result.name`
and `verdict.client_request_id.raw_id`. Read `bot.offhand_item` for the full
server observation, including when the main inventory is full.

`await bot.clear_creative_inventory([0, 8, 17])` clears selected slots in
order. Omit the list to check all 36 main inventory slots. Each result includes
its slot, status and any server verdict. The status records an observed clear,
an already empty slot, an unknown slot, a rejection, or an unconfirmed result.
`result.complete` requires each selected slot to be observed empty at return.

Pass `include_armor=True` to clear head, chest, legs and feet after the selected
main inventory slots. Pass `[]` to select armor only. When a confirmed empty
main inventory slot is available, the SDK moves each equipped piece there,
including to a slot outside the selection. The server's receipt must
identify the moved stack before the SDK destroys it. On protocol 2225, when
all 36 main inventory slots are confirmed occupied, the SDK destroys each equipped
piece in its own armor slot and requires a matching zero-quantity verdict
and a server observation of the empty slot. Clearing the offhand requires
a separate opt-in.

With this option, `result.armor` reports the four armor outcomes in order.
`result.slots` still reports the selected main inventory slots. Each armor
outcome has a `staging_slot` and `unequip` and `destroy` request progress when
those steps were prepared. Direct destruction records `destroy` with action
`"destroy_armor"` and leaves `staging_slot` and `unequip` empty.
`staged` is `"confirmed"` when the moved stack is
still observed there, `"unknown"` when its presence cannot be confirmed, and
`None` when there is no outstanding staged stack to report. An unobserved armor
slot is `"unknown"`. A rejection or an unconfirmed change stops further armor
requests and leaves the remaining outcomes `"pending"`. If there is neither
a confirmed empty staging slot nor a confirmed full main inventory, the
operation raises `RuntimeError`.
`result.complete` also requires all four armor slots to be observed empty.

Pass `include_crafting_grid=True` to clear the personal 2×2 crafting grid
after the selected main inventory and armor slots. For example,
`await bot.clear_creative_inventory([], include_crafting_grid=True)` selects
only the grid. Its `CreativeCraftingGridClearResult.crafting_grid` contains
four outcomes in native slot order (28–31). `result.slots` still reports
the main inventory selection, and `result.armor` is empty when armor clearing
was omitted. Each known nonempty grid stack is destroyed in place. Unknown
and already empty grid slots require no request. `result.complete` also
requires each selected grid slot to be observed empty. If a planned grid
destroy reaches the write with a changed slot or a request already in flight
for that slot, it raises `RuntimeError` before sending.

Pass `include_offhand=True` to check the offhand after the selected main
inventory, armor and crafting slots. Use
`await bot.clear_creative_inventory(slots=(), include_offhand=True)` for just
the offhand. `CreativeOffhandClearResult.offhand` reports the native request
slot 1 separately from `result.slots`, with the same statuses and verdict as
the other single-slot results. Unselected armor and crafting results are
empty tuples. The SDK destroys the latest fully observed offhand stack in
one request, directly in the offhand. A confirmed empty or unobserved
offhand requires no request. `result.complete` also requires the offhand to
be confirmed empty. The offhand requires a current personal inventory window
on protocol 2225. The SDK rechecks that window and the bulk clear's deadline
at submission. A clear requires both the matching zero-quantity verdict
and a full server observation of the empty offhand by return. A success
verdict without that evidence reports `"unconfirmed"`.

Timeout, disconnect and other interruptions of a started fill or bulk clear
preserve the original exception. Read `error.creative_progress.requests` for
the slot, action, request ID, submission and any confirmed verdict of each
prepared request. `submitted` is `True` after a transport send or server
verdict, `False` before any transport attempt, or `None` when a transport
attempt began without confirmation. Grid destroy requests use the
`"destroy_grid"` action and offhand destroy requests use `"destroy_offhand"`
to identify their slots independently of the main inventory. A step absent from the list was never
prepared. An interrupted bulk clear also includes `creative_progress.clear_result`
with partial slot results and pending slots. Use these results and reconcile
the current inventory before retrying an interrupted operation.

These actions require creative mode and an open player inventory window.
Outside creative mode they raise `PermissionError` before sending an item
request. A retained entry from a replaced catalog or a previous session cannot
be used for a new request.
