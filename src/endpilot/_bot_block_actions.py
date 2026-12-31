"""Block Actions for the joined player."""

import asyncio
from collections.abc import Callable, Iterable, Sequence
from math import inf, isfinite
from typing import Literal
from weakref import ref

from bedrock_protocol import GameType

from ._navigation_attempt import NavigationRouteView
from .navigation import NavigationRules, _collection_rules
from .block_raycast import MiningFaceResult
from .block_location import _cell
from .blocks import (
    BlockObservation, BlockUpdate, MiningAborted, MiningEvent,
    MiningTarget,
)
from .collection import (
    BlockCollection, BlockCollectionBatch, CollectionTargetQueue, CountedBlockCollection, MixedCollectionBatch,
)
from .collection_storage import CollectionStorage
from .containers import ContainerWindow
from .entity_state import EntityState
from .harvest import HarvestTool, HarvestToolChest
from .inventory import (
    _stack_snapshot,
)
from .passages import _PassageClickUnavailable, _PassageObservation, _observed_empty_passage_hand, _read_passage
from .placement import (
    BoatPlacementResult, EntityPlacementResult, PlacementResult, observe_entity_placement, observe_placement,
    WaterBucketFillResult, observe_water_bucket_fill,
)
from .player_state import (
    PlayerEffect,
)


from ._bot_features import joined
from ._bot_scope import _scope_subscription

class BlockActions:
    @property
    def interaction_idle(self) -> bool:
        """No active mining, collection, placement, window, stack request or item use.

        This describes local interaction ownership. It cannot prove a stable
        stance, an earlier action's effect, or that a chosen slot is valid.
        """
        return self.session_end is None and self._live.interaction_idle

    async def use_item_on(
        self, position: tuple[int, int, int], face: int = 1,
        click_pos: tuple[float, float, float] | None = None,
    ) -> None:
        """Submit one main-hand click at a block face and optional block-local point.

        Returns after sending the input. Observe the relevant server effect separately.
        An unresolved click on the same door or fence gate reserves that passage.
        """
        self._require_inventory_enabled()
        containers, blocks = self._live.containers, self._live.blocks
        joined(containers, blocks)
        await self.wait_for_position_sync()
        await containers.click_block(position, blocks, face=face, click_pos=click_pos)

    async def open_wooden_door(
        self, lower: tuple[int, int, int], *, timeout: float = 5,
    ) -> Literal["already_open", "opened", "unconfirmed"]:
        """Observe or open a known, dry wooden door without toggling an open door.

        Pass the lower half. To open a closed door, first aim at either half
        and use an observed empty main hand. No aiming, movement, or terrain
        request is performed here. Protocol 2259 supports verified dry oak pairs.
        This action does not own navigation.

        "opened" requires a matching server block change after one submitted
        click; "already_open" needs no click. Neither result proves passage
        or excludes concurrent server-side interactions. "unconfirmed" may
        mean a click was submitted: there is no automatic retry.
        """
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("door opening requires a positive finite timeout")
        blocks, inventory, containers, session, movement = (
            self._live.blocks, self._live.inventory, self._live.containers, self._session, self._live.movement,
        )
        joined(blocks, session)

        def current():
            if (self._live.blocks is not blocks or self._session is not session or self._live.movement is not movement
                    or self.session_end is not None
                    or blocks._closed or blocks.dimension_id != dimension
                    or self._live.inventory is not inventory or self._live.containers is not containers):
                return None
            state = _read_passage(blocks, lower, direct=True)
            return state if state is not None and len(state.parts) == 2 else None

        def empty_hand(selection=None):
            if (inventory.held_item.predicted_count is not None
                    or not blocks.mining.available or self._navigation_passage_permission() is False):
                return False
            return _observed_empty_passage_hand(inventory, selection=selection)

        dimension = blocks.dimension_id
        before = current()
        if before is None:
            return "unconfirmed"
        if before.opened:
            return "already_open"
        if inventory is None or containers is None or movement is None or not empty_hand():
            return "unconfirmed"

        watch = None
        def observed_external_open():
            state = current()
            return state is not None and state.opened and before.matches_toggle(state)

        try:
            async with asyncio.timeout(timeout):
                await self.wait_for_position_sync(timeout)
                if observed_external_open():
                    return "already_open"
                if current() != before or not empty_hand():
                    return "unconfirmed"
                reach = blocks.ordinary_block_use_selection_range
                hit = self.raycast_block(max_distance=reach)
                x, y, z = lower
                if (hit.status != "hit" or hit.dimension_id != dimension
                        or hit.position not in (lower, (x, y + 1, z)) or hit.face not in range(6)
                        or hit.click_pos is None or hit.distance is None or not 0 < hit.distance <= reach
                        or not blocks._use_position_in_range(movement.input_position, hit.position)):
                    return "unconfirmed"
                watch = _PassageObservation(blocks, lower, 2, self._navigation_passage_permission)
                revision = watch.revision
                eye = movement.input_position
                selection = inventory.selected_slot, inventory.selection_revision
                watch.arm(before)
                owner = asyncio.current_task()

                def before_send():
                    if owner is not None and owner.cancelling():
                        raise asyncio.CancelledError
                    if (current() != before or watch.revision != revision or movement.input_position != eye
                            or not empty_hand(selection) or self.raycast_block(max_distance=reach) != hit):
                        raise _PassageClickUnavailable("wooden door opening changed before submission")
                    watch.submitted = True

                await containers.click_block(hit.position, blocks, face=hit.face, click_pos=hit.click_pos,
                                             _before_send=before_send, _passage_owner=watch)
                receipt = await asyncio.shield(watch.receipt)
                if (receipt is not None and receipt[0].opened and before.matches_toggle(receipt[0])
                        and watch.revision == receipt[1] and current() == receipt[0]):
                    return "opened"
        except _PassageClickUnavailable:
            # Another actor may have already opened the door before this
            # attempt reached the wire. In that case we did not toggle it.
            if (watch is None or not watch.submitted) and observed_external_open():
                return "already_open"
        except TimeoutError:
            pass
        finally:
            if watch is not None:
                watch.release()
        return "unconfirmed"

    async def place_block(
        self, against: tuple[int, int, int], *, face: int,
        expected_runtime_id: int | None = None, expected_block_name: str | None = None,
        replace: bool = False, click_pos: tuple[float, float, float] | None = None, timeout: float = 15,
        anchor_input: bool = False,
    ) -> PlacementResult:
        """Attempt survival placement with one click on ``against``.

        By default, the target is observed air adjacent to the support face.
        Clicking observed vanilla short grass requires ``replace=True``,
        which targets the clicked cell. A failed target precondition sends no click.

        anchor_input binds an ordinary center-face click to the current
        supported pose and ray. It requires a full support and adjacent air.

        Supply exactly one expected value, a runtime ID from this session or
        a fully qualified vanilla block name. Name matching resolves the
        target's newly observed main-layer ID using the trusted vanilla palette.
        The target change and the selected slot's one-item decrease are independent
        server observations. Identifying who placed the block requires separate evidence.
        """
        self._require_inventory_enabled()
        containers, blocks, creative = self._live.containers, self._live.blocks, self._live.creative
        joined(containers, blocks, creative)
        if anchor_input and (replace or click_pos is not None):
            raise ValueError("anchor_input requires ordinary adjacent center-face placement")
        options = dict(face=face, expected_runtime_id=expected_runtime_id, expected_block_name=expected_block_name,
                       replace=replace, click_pos=click_pos, timeout=timeout)
        result = await observe_placement(
            containers, blocks, creative, against, **options, _anchor_input=anchor_input,
        )
        if self._live.blocks is blocks:
            self._notify_placement_completion(result, self._placement_completion_observers,
                                              "placement completion observer failed")
        return result

    @property
    def ordinary_placement_selection_range(self) -> float:
        """Default selection range for an ordinary placement plan in this session.

        Observed Survival on protocols 2225 and 2259 uses the native Touch
        block selection limit of 6.7. Other modes/protocols retain 5.0.
        A valid selection is not a server placement or inventory receipt.
        """
        return joined(self._live.blocks).ordinary_placement_selection_range

    def _notify_placement_completion[Result: PlacementResult | EntityPlacementResult](
        self, result: Result, observers: dict[object, tuple[Callable[[Result], None], bool]], error_message: str,
    ) -> None:
        creative = isinstance(result, EntityPlacementResult) and result.reason == "creative_observations_complete"
        if not observers or (result.reason != "observations_complete" and not creative):
            return
        # The reader can finish before its done callback clears the observers.
        state = self._get_session_end_state()
        if state is None or state.result is not None:
            return
        for key, (callback, include_creative) in tuple(observers.items()):
            if key not in observers or (creative and not include_creative):
                continue
            try:
                callback(result)
            except (Exception, asyncio.CancelledError) as error:
                asyncio.get_running_loop().call_exception_handler({
                    "message": error_message, "exception": error, "callback": callback,
                })

    @_scope_subscription
    def subscribe_placement_completions(self, callback: Callable[[PlacementResult], None]) -> Callable[[], None]:
        """Observe future complete results from this Client's ``place_block`` in the joined session.

        The synchronous callback receives the same immutable result just before
        the action returns, once the target change and the selected stack's
        one-item decrease have both been observed. Those observations establish
        no server attribution. The returned function unsubscribes and can be
        called repeatedly. Registrations end with the session.
        """
        return self._subscribe_placement_completion(callback, lambda bot: bot._placement_completion_observers)

    def _subscribe_placement_completion[Result](
        self, callback: Callable[[Result], None],
        observers: Callable[["BlockActions"], dict[object, tuple[Callable[[Result], None], bool]]],
        *, include_creative: bool = False,
    ) -> Callable[[], None]:
        self._require_inventory_enabled()
        state = self._get_session_end_state()
        if self._session is None or state is None:
            raise RuntimeError("player has not joined")
        if state.result is not None:
            raise ConnectionError("placement completion subscription stream is closed")
        key = object()
        observers(self)[key] = (callback, include_creative)
        owner_ref = ref(self)

        def unsubscribe() -> None:
            owner = owner_ref()
            if owner is not None:
                observers(owner).pop(key, None)

        return unsubscribe

    async def fill_water_bucket(
        self, position: tuple[int, int, int], *, timeout: float = 15,
    ) -> WaterBucketFillResult:
        """Click an observed main-layer water source once with a selected empty bucket in Survival.

        Aim at the source before calling. With stacked buckets, an observed empty
        main inventory slot is required and the server chooses the destination.
        The result preserves independent observations of source removal, the
        selected slot's change, and the water bucket's destination. Those server
        effects carry no request ID linking them to the click. On cancellation,
        the exception's ``placement_progress`` holds the observations so far.
        """
        self._require_inventory_enabled()
        session = self._session
        containers, blocks, creative = self._live.containers, self._live.blocks, self._live.creative
        joined(session, containers, blocks, creative)
        return await observe_water_bucket_fill(containers, blocks, creative, lambda: session.item_registry,
                                               position, timeout=timeout)

    async def place_entity(
        self, position: tuple[int, int, int], *, face: int = 1, timeout: float = 15,
    ) -> EntityPlacementResult:
        """Place a supported held item with one click on observed terrain.

        On protocol 2225, Creative and Survival use the same item, face,
        surface, and clearance rules for the supported spawn eggs below.
        Other Creative placements use face ``1``. Armor stands use dry
        stone tops with observed clearance. In Survival on protocol 2225,
        they also accept dry oak plank and dirt tops.
        End crystals need obsidian or bedrock with the same clearance.
        Creative supports all 22 boats and rafts on source water and the
        open dry floors described below. Plain,
        chest, and hopper minecarts use ordinary straight ``minecraft:rail``
        with ``rail_direction`` of ``0`` or ``1``, or powered east-west
        ``minecraft:golden_rail`` with ``rail_direction=1`` and
        ``rail_data_bit=1``.
        Completion observes a matching initial spawn and a full 36-slot main
        inventory packet repeating the submitted stack.

        In Survival, plain, chest, and hopper minecarts use ordinary, powered,
        activator, or inactive detector rails.

        In Survival and Creative on protocol 2225, all 22 boats and rafts use the
        center of an open, dry stone or packed ice top with an observed level
        2-by-2 floor extending east and south from the clicked block, air
        in both layers directly above it, and clear surrounding collision.
        In Survival, a plain oak boat on dry stone also allows one upper or lower
        ``minecraft:smooth_stone_slab`` directly above the southeast corner.
        An upper slab keeps the open-floor spawn position. A lower slab
        requires two more level, dry stone blocks immediately west of the
        floor and changes the initial spawn's X offset to ``0.3`` from the
        clicked block. The rest of the footprint and surrounding collision
        checks still apply.

        Cow, pig, zombie, and villager eggs use stone, grass block, dirt, or
        oak plank tops, or horizontal stone faces with observed clearance.
        Ordinary protocol 2225 land eggs on stone tops check two air cells
        directly above the stone. Creaking, enderman, and wither skeleton eggs
        require three air cells in the center column. Camel, camel husk, iron
        golem, and ravager eggs check a centered 3-by-3-by-3 volume for air.
        In Survival and Creative, camels, iron golems, and ravagers allow
        one neighboring stone at spawn-foot height in a cardinal direction.
        The predicted center is half the actor's width from that stone face.
        Both layers of the volume and layer 1 of the clicked stone must be
        observed. Allow room for wider mobs beyond the checked
        cells. Cod, salmon, and tropical fish eggs use a stone top under one
        or two cells of source water. Cod also accepts one cell of horizontally
        flowing water at liquid depth 1. The water column needs air above it
        and a clear second layer throughout. Survival completion records the
        matching initial spawn position and a one-item decrease in the selected
        slot, even if the actor moves before both observations arrive.
        """
        return await self._place_entity(position, EntityPlacementResult, face=face, timeout=timeout)

    async def place_oak_boat(
        self, position: tuple[int, int, int], *, timeout: float = 15,
    ) -> BoatPlacementResult:
        """Click observed source water once while holding an oak boat in Survival.

        The result reports a new boat spawn at the click point and a one-item
        decrease in the selected slot, when each is observed after submission.
        These server observations carry no request ID linking them to the click.
        """
        return await self._place_entity(position, BoatPlacementResult, timeout=timeout)

    async def _place_entity[Result: EntityPlacementResult](
        self, position: tuple[int, int, int], result_type: type[Result], *, face: int = 1, timeout: float,
    ) -> Result:
        self._require_inventory_enabled()
        session = self._session
        containers, blocks, creative, entities = self._live.containers, self._live.blocks, self._live.creative, self._live.entities
        joined(session, containers, blocks, creative, entities)
        result = await observe_entity_placement(
            containers, blocks, creative, entities, lambda: session.item_registry, position,
            result_type=result_type, face=face, timeout=timeout,
        )
        if self._session is session:
            self._notify_placement_completion(result, self._entity_placement_completion_observers,
                                              "entity placement completion observer failed")
        return result

    @_scope_subscription
    def subscribe_entity_placement_completions(
        self, callback: Callable[[EntityPlacementResult], None], *, include_creative: bool = False,
    ) -> Callable[[], None]:
        """Observe complete results from this Client's entity placements in the joined session.

        The synchronous callback receives the same immutable result once before
        a successful Survival ``place_entity`` or ``place_oak_boat`` call returns
        with a matching spawn and a selected slot decrease. Set
        ``include_creative=True`` to also receive ``place_entity`` completions
        in Creative, including supported boats, rafts, and minecarts. These
        require a matching initial spawn and a full 36-slot main inventory
        report of the unchanged stack. The observations carry no server attribution.
        The returned unsubscriber can be called repeatedly. Registrations end
        with the session.
        """
        return self._subscribe_placement_completion(
            callback, lambda bot: bot._entity_placement_completion_observers, include_creative=include_creative,
        )

    async def open_container(
        self, position: tuple[int, int, int], *, face: int = 1, timeout: float = 15,
        expected_type: Literal["WORKBENCH"] | None = None, anchor_input: bool = False,
    ) -> ContainerWindow:
        """Use a block and wait for the server's container-open response.

        On protocol 2225, request an announced but unobserved target section
        within the opening timeout before clicking. No click is retried.
        Set expected_type="WORKBENCH" to require an idle container session and
        an observed crafting table. Return the installed window instance or
        fail if a different window opens. Pass that instance to close_container(expected_window=...).
        With anchor_input=True, the scoped ingredient and grid craft methods
        also require the opening input origin, dry support and target sightline.
        """
        self._require_inventory_enabled()
        joined(self._live.containers, self._live.blocks)
        if expected_type not in (None, "WORKBENCH"):
            raise ValueError("expected_type must be WORKBENCH or None")
        return await self._live.containers.open(
            position, self._live.blocks, face=face, timeout=timeout, _observe_target=True,
            _expected_type=expected_type, _anchor_input=anchor_input,
        )

    @property
    def ordinary_block_use_selection_range(self) -> float:
        """Face selection range for ordinary block use, before the BlockPos check."""
        return joined(self._live.blocks).ordinary_block_use_selection_range

    def block_use_in_range(self, position: tuple[int, int, int], point: tuple[float, float, float],
                           *, eye: tuple[float, float, float] | None = None, placement: bool = False) -> bool:
        """Check a clicked block and world-space hit point from the input or planned eye.

        Pass the support block and placement=True for placement. Check visibility and server effects separately.
        """
        return joined(self._live.blocks).block_use_in_range(position, point, eye=eye, placement=placement)

    @property
    def ordinary_chest_selection_range(self) -> float:
        """Chest face budget. Survival also checks the integer chest position."""
        return joined(self._live.blocks).ordinary_chest_selection_range

    async def open_entity_container(self, runtime_id: int, *, timeout: float = 15) -> ContainerWindow:
        """Open an observed chest minecart, hopper minecart, chest watercraft,
        horse, donkey, mule, or adult tamed llama.

        For chest watercraft, horses, donkeys, mules, and llamas, submit
        set_sneaking(True) and keep the observed main hand empty.
        Open horse, donkey, mule, and llama equipment on foot.
        The click waits for server-reported sneaking within the same timeout.
        The method leaves your pose alone.
        Return the matching server-opened window. Use wait_for_container_slots
        for its contents. A horse opened through this method supports single-item
        transfers of a saddle in slot 0 or horse armor in slot 1. Equipment transfers
        use take_from_container() or put_into_container().
        A complete donkey or mule window with a declared saddle slot also supports
        single-item saddle transfers in slot 0. Full 16-slot contents on a donkey
        or mule with a chest allow splitting or merging stacks between cargo
        slots 1–15 and main inventory through those same methods.
        A complete llama window with a declared carpet slot supports single-carpet
        transfers through those methods at slot 0. A chested llama with a
        complete strength-based layout also supports transfers at cargo slots
        1 through the last observed slot.
        Chest watercraft and hopper minecart transfers require matching
        27-slot and 5-slot windows, respectively.
        """
        self._require_inventory_enabled()
        joined(self._live.containers, self._live.entities)
        return await self._live.containers.open_entity(runtime_id, self._live.entities, timeout=timeout)

    @property
    def mining_target(self) -> MiningTarget | None:
        """The active held target; block changes are observed separately."""
        return joined(self._live.blocks).mining.target

    @property
    def ordinary_mining_selection_range(self) -> float:
        """Selection limit for ordinary collection and digging plans.

        Reported Survival uses the direct Touch mining selection range.
        Creative and unknown modes retain the conservative ordinary planning
        limit, rather than extrapolating direct selection to unverified plans.
        A selection does not guarantee a server break or pickup.
        """
        return joined(self._live.blocks).ordinary_mining_selection_range

    def mining_face(self, position: tuple[int, int, int]) -> MiningFaceResult:
        """Sample visible mining faces within reach of the current input eye.

        The query sends no packets and keeps the current aim. A finite search
        with no hit yields no_sample unless observed geometry proves exclusion.
        """
        return joined(self._live.blocks).mining_face(position)

    def can_mine_block(self, position: tuple[int, int, int]) -> bool | None:
        """Check cached conditions for an ordinary break with automatic aim.

        Survival checks supported materials and geometry. On the protocol 2225
        vanilla palette, creative checks dry, grounded attempts on plain dirt
        and obsidian with an empty hand, or plain dirt with a diamond sword.
        True confirms the supported conditions. False means the known block,
        geometry or hand rules out the attempt. Unverified conditions return None,
        including creative targets outside the current automatic aim range.
        The query keeps the current aim and sends no packets. Drops and completion
        depend on the server.
        """
        position = _cell(position, label="mining position")
        blocks, session = self._live.blocks, self._session_end_state
        if blocks is None or session is None or session.result is not None:
            return None
        mode = self.game_mode
        if mode == GameType.SURVIVAL:
            return blocks.can_mine_block(position)
        if mode == GameType.CREATIVE:
            size = self._live.player_state._collision_size if self._live.player_state is not None else (None, None)
            return blocks.can_mine_block(position, creative=True, creative_hand=self._creative_mining_hand(),
                                         creative_size=size)
        return None

    def _creative_mining_hand(self) -> Literal["minecraft:air", "minecraft:diamond_sword"] | None:
        player, inventory = self._live.player_state, self._live.inventory
        if (self.protocol.number != 2225 or player is None or inventory is None
                or player._closed or player._disconnected or player.is_dead):
            return None
        abilities = player.abilities
        mine = 1 << int(self.protocol.binding.AbilitiesIndex.MINE)
        if (not (abilities.abilities_set & abilities.ability_values & mine) or player._observed_flying is not False
                or player.flight_target(require_permission=False)[0] is not False):
            return None
        slot = inventory.selected_slot
        held = inventory._known_main_transfer_slot(slot)
        if not (inventory._has_confirmed_selection(slot, held)
                and inventory._main_slot_agrees_with_equipment(slot, _stack_snapshot(held))):
            return None
        if held.id == 0:
            return "minecraft:air"
        registry = self.item_registry
        if registry is not None and registry.name_for_id(held.id) == "minecraft:diamond_sword":
            return "minecraft:diamond_sword"
        return None

    def estimate_mining_ticks(self, position: tuple[int, int, int]) -> int | None:
        """Estimate nominal break ticks for the current hand and observed block.

        Requires a supported vanilla protocol 2225 block and a stationary,
        grounded survival stance. Dry estimates support applicable Efficiency
        I–V and either no observed status effects or only Haste I.
        A tool with Efficiency I–V can also have Unbreaking I–III.
        With a confirmed unenchanted tool that qualifies for drops, dry
        estimates also support Haste II–III, Mining Fatigue I–III, and Haste
        I–III combined with Mining Fatigue I–III. Each effect in these cases
        needs a current report for the local player.

        Fully submerged estimates require a verified vanilla hashed palette,
        a confirmed still source-water pool with known support, an unenchanted
        tool that qualifies for drops, and a confirmed empty head slot or iron
        helmet. The head slot needs a current server description and no
        unsettled equipment request. An empty head slot or a plain iron
        helmet divides speed by five. An iron helmet with only Aqua Affinity I
        uses the dry speed. Haste and Mining Fatigue I–III, alone or together,
        also require current local effect reports and a nonzero encoded
        progress rate. All applicable speed factors apply before rounding.

        Unknown conditions yield None. The query sends no packets and
        preserves the current aim and mining target. Nominal ticks assume
        the observed conditions persist and are separate from server
        completion ticks and network latency.
        """
        position = _cell(position, label="mining position")
        tools, session = self._live.harvest_tools, self._session_end_state
        if tools is None or session is None or session.result is not None:
            return None
        return tools.estimate_mining_ticks(position)

    @_scope_subscription
    def subscribe_mining_events(self, callback: Callable[[MiningEvent], None]) -> Callable[[], None]:
        """Observe mining outcomes on this session's event loop and return an unsubscribe callback.

        Completion reports observed air at the target, regardless of what broke
        it. Creative finish observes a matching update for up to 15 seconds.
        """
        return joined(self._live.blocks).mining.subscribe(callback)

    async def start_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        """Begin holding an observed target; return its submitted client tick."""
        return await joined(self._live.blocks).mining.start_mining(position, face=face)

    async def continue_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        """Continue holding this block or release the old target and start this one."""
        return await joined(self._live.blocks).mining.continue_mining(position, face=face)

    async def stop_mining(self) -> int | None:
        """Stop the active break or release held input, returning the release tick if sent."""
        return await joined(self._live.blocks).mining.stop_mining()

    async def finish_mining(self, position: tuple[int, int, int], *, face: int = 1) -> int:
        """Submit an instant break in confirmed creative mode; return the input tick."""
        self._require_inventory_enabled()
        return await joined(self._live.blocks).mining.finish_mining(position, face=face)

    async def mine_block(
        self, position: tuple[int, int, int], *, face: int | None = 1, timeout: float = 15,
        replace_current: bool = False, allow_source_water: bool = False,
        continue_guard: Callable[[], bool] | None = None,
    ) -> BlockUpdate:
        """Mine until a server block update.

        Face None selects and aims at a visible mining face without moving.
        Raise MiningFaceUnavailable if automatic selection cannot submit START.
        Pass replace_current=True to take over an active break after its release.
        Raise MiningAborted if a stop or replacement wins before the matching update.
        An optional continue_guard admits START and continued breaking only
        while it returns True; the mining owner still performs normal release.
        Pass allow_source_water=True to also accept same-cell primary-layer source
        water for the verified initial states in a vanilla protocol 2225 hashed world.

        If the final mining release enters the transport but does not return
        successfully, the exception has `mining_release_unconfirmed=True`.
        Reconnect before mining again. If an exception interrupts the call
        after a matching update, its `break_receipt` holds that BlockUpdate
        independently of the release outcome.
        """
        if continue_guard is not None and not callable(continue_guard):
            raise TypeError("continue_guard must be callable")
        def admit_start():
            if continue_guard() is not True:
                raise MiningAborted("mining guard refused START")

        return await joined(self._live.blocks).mining.mine_block(
            position, face=face, timeout=timeout, replace_current=replace_current,
            allow_source_water=allow_source_water,
            before_start=admit_start if continue_guard is not None else None,
            _continue_guard=continue_guard,
        )

    async def collect_block(
        self, position: tuple[int, int, int], *, ticks: int = 160,
        search_radius: int = 8, timeout: float = 15, prefer_current: bool = False,
        rules: NavigationRules | None = None, route_guard: Callable[[NavigationRouteView], bool] | None = None,
    ) -> BlockCollection:
        """Approach an observed block, equip a tool and try one break and pickup.

        Optional rules select movement for the approach and bound drop pursuit.
        They replace search_radius and must disable route edits and passage actions.
        Return the evidence available when the attempt ends. Collection
        requires a matching drop, pickup by this player and a confirmed main
        inventory increase. Approach and active pickup share ticks, including
        charged neutral input. With no ticks left, the player can still
        receive a pickup. One timeout covers approach, equipment, break
        and active pickup. Required release can outlast it. prefer_current
        first tries a proved fixed stance. For multiple drops it can then
        walk up to two dry edges toward the cleared cell within the remaining ticks.
        BlockCollection.drop_origin_route reports that step separately from
        actor-bound pickup_routes. A synchronous route_guard(view)
        must return True at adoption and on live checks (view.nodes is empty off route). Reconnect before mining again
        if mining_release_unconfirmed is set; pickup evidence remains valid.
        """
        self._require_inventory_enabled()
        return await joined(self._live.block_collector).collect(
            position, ticks=ticks, search_radius=search_radius, timeout=timeout,
            prefer_current=prefer_current, route_guard=route_guard, rules=_collection_rules(rules, search_radius),
        )

    async def collect_target_at_stance(
        self, target: MiningTarget, *, stand_position: tuple[int, int, int],
        expected_item_id: int, timeout: float = 15, pickup_wait_timeout: float | None = None,
        route_guard: Callable[[NavigationRouteView], bool] | None = None,
    ) -> BlockCollection:
        """Try one fixed-face break and passive pickup from a dry standing cell.

        Queue, equipment, break and pickup share one timeout. An optional
        pickup_wait_timeout limits passive waiting after the matching drop is observed,
        without extending the overall timeout. A timed-out live matching drop
        retains its pending pickup observer. The current
        stance and optional route_guard(view) are rechecked at mining START.
        This call does not approach the block or follow the drop. A collected
        result requires one identified drop of the registered expected item,
        an own pickup receipt and matching observed main-inventory gain.
        Client stance checks are not a fresh server position acknowledgement.
        Reconnect before mining again if mining_release_unconfirmed is set.
        """
        self._require_inventory_enabled()
        joined(self._live.block_collector)
        if not isinstance(target, MiningTarget):
            raise TypeError("target must be a MiningTarget")
        if type(target.face) is not int or not 0 <= target.face <= 5:
            raise ValueError("mining face must be an integer from 0 to 5")
        if (type(expected_item_id) is not int or not expected_item_id
                or self.item_registry is None or self.item_registry.name_for_id(expected_item_id) is None):
            raise ValueError("expected_item_id must be a registered nonzero network item ID")
        return await self._live.block_collector.collect_target_at_stance(
            target, stand_position=stand_position, expected_item_id=expected_item_id, timeout=timeout,
            route_guard=route_guard, pickup_wait_timeout=pickup_wait_timeout,
        )

    async def collect_targets(
        self, positions: Iterable[tuple[int, int, int]], *, count: int | None = None,
        ticks: int = 160, search_radius: int = 8, timeout: float = 15, tool_chest: HarvestToolChest | None = None,
        tool_chests: Sequence[HarvestToolChest] | None = None, storage: CollectionStorage | None = None,
        additions: CollectionTargetQueue | None = None, target_start_timeout: float | None = None,
        pickup_wait_timeout: float | None = None, break_start_timeout: float | None = None,
        drop_follow_start_timeout: float | None = None, work_timeout: float | None = None,
        rules: NavigationRules | None = None,
    ) -> BlockCollectionBatch:
        """Collect unique targets in input order, up to count.

        Optional rules replace search_radius for block and pickup routes and must
        disable route edits and passage actions.

        Apply the movement and wait budgets to each target. Stop at the first
        result whose status is not collected or whose mining release is
        unconfirmed. An exception can carry known progress in its
        collection_progress attribute.

        A finite, nonnegative target_start_timeout caps when another target
        may start. Waiting for another collection counts toward the cutoff,
        but the call may still wait for the lock or a started target to finish.
        This does not change the per-target timeout.
        Unattempted positions stay in positions, with no result for them.
        The target queue stops admitting additions after the same cutoff.

        A finite, nonnegative pickup_wait_timeout sets a cutoff from the start
        of the call for passively waiting on pickup receipts after mining.
        At that cutoff, return the evidence already observed. It does not
        shorten the break, a release, an active follow or a storage operation.
        Pair it with target_start_timeout to stop starting targets at expiry.

        A finite, nonnegative break_start_timeout limits when a mining START
        may enter the transport, measured from this call's entry. It does not
        bound delivery to the server. A refused attempt reports
        break_start_timeout; a START already submitted can finish normally.
        This cutoff is independent of target admission and passive pickup
        waiting. It does not interrupt an in-progress approach, tool change,
        pickup, or release, or guarantee the batch's return time.

        A finite, nonnegative drop_follow_start_timeout sets a cutoff from
        call entry for the first directed input of each ordinary pickup follow
        to enter the transport, not for delivery to the server. It does not
        cancel an already-started follow, shorten passive pickup waiting, or
        limit storage navigation or transfers.

        A finite, nonnegative work_timeout is an alternative to the four
        phase cutoffs above, measured from call entry including queueing.
        It stops new targets or mining STARTs, caps passive pickup waiting,
        and stops submitting directed inputs for an ordinary drop follow.
        It does not cut short releases, an already submitted break, approach,
        equipment or storage work. The per-target timeout still applies;
        this is not a batch return or server delivery deadline. Do not
        combine it with individual phase cutoffs.

        Pass a fresh additions queue to admit more coordinates during this
        call. Initial and added targets share the count limit. Admitting a
        coordinate snapshots its current block and includes it in positions.

        With tool_chest, a confirmed inventory shortage can trigger one trip
        to the specified chest for that target, then a return to the target.
        Each leg gets the same movement budget. See the target result's
        tool_acquisition for the chest and transfer evidence.

        Alternatively, pass tool_chests to try a sequence in order. A
        confirmed shortage in a closed chest or an unreachable approach
        before clicking permits the next attempt. Read tool_refill_attempts
        for the sequence of outcomes on each target.

        With storage, a sole live drop blocked by a fully observed inventory
        can trigger one trip to store an authorized stack. The next target
        requires a complete transfer, matching close and confirmed pickup
        of the original drop. Read storage_attempt for the target's evidence.
        """
        self._require_inventory_enabled()
        return await joined(self._live.block_collector).collect_targets(
            self, positions, count=count, ticks=ticks, search_radius=search_radius, timeout=timeout,
            tool_chest=tool_chest, tool_chests=tool_chests, storage=storage, additions=additions,
            target_start_timeout=target_start_timeout, pickup_wait_timeout=pickup_wait_timeout,
            break_start_timeout=break_start_timeout, drop_follow_start_timeout=drop_follow_start_timeout,
            work_timeout=work_timeout, rules=_collection_rules(rules, search_radius),
        )

    async def collect_by_count(
        self, names: str | int | Iterable[str] | Iterable[int], *, item_id: int, count: int,
        radius: int = 16, refresh_candidates: bool = False, wait_for_candidates: bool = False,
        work_timeout: float | None = None, ticks: int = 160, search_radius: int = 8, timeout: float = 15,
        rules: NavigationRules | None = None,
        tool_chest: HarvestToolChest | None = None, tool_chests: Sequence[HarvestToolChest] | None = None,
        storage: CollectionStorage | None = None,
    ) -> CountedBlockCollection:
        """Collect a positive count of one item from nearby observed matching blocks.

        Optional rules replace search_radius for block and pickup routes.
        They must disable route edits and passage actions.
        Set wait_for_candidates to wait for the first match or a complete
        empty search when terrain is still loading. A shared work_timeout
        limits admission of further actions across the entire collection.

        Snapshot candidates in distance order. Pass refresh_candidates=True
        to check the same starting sphere for new coordinates after each
        exhausted batch. The check uses cached observations and ends when
        there are no new candidates. Skip a changed block only before START
        in the same world generation. If a face search is unreachable or
        range-limited before movement, try the next candidate without
        changing permissions. Without chest operations a known single
        drop can remain pending while the next candidate is attempted.
        Stop on unresolved movement or writes.
        The result counts confirmed main-inventory gains for item_id and can
        exceed count. Exceptions carry known collection_progress.

        Pass tool_chest or tool_chests to enable the same shortage refills as
        collect_targets. A change during an unsettled ordered refill ends
        the batch. Pass storage to free space as in collect_targets.
        """
        self._require_inventory_enabled()
        return await joined(self._live.block_collector).collect_by_count(
            self, names, item_id=item_id, count=count, radius=radius, refresh_candidates=refresh_candidates, ticks=ticks,
            search_radius=search_radius, timeout=timeout, tool_chest=tool_chest, tool_chests=tool_chests,
            rules=_collection_rules(rules, search_radius), storage=storage, wait_for_candidates=wait_for_candidates, work_timeout=work_timeout,
        )

    async def collect_vein_by_count(
        self, seed: tuple[int, int, int], *, item_id: int, count: int, max_blocks: int = 100,
        max_distance: int = 16, flood_radius: int = 1, ticks: int = 160,
        search_radius: int = 8, timeout: float = 15, tool_chest: HarvestToolChest | None = None,
        tool_chests: Sequence[HarvestToolChest] | None = None, storage: CollectionStorage | None = None,
        rules: NavigationRules | None = None,
    ) -> CountedBlockCollection:
        """Collect a positive count of one item from an observed block vein.

        Optional rules replace search_radius for block and pickup routes and must
        disable route edits and passage actions.

        Snapshot the candidates in find_block_vein order and attempt known
        matches even when search_complete is false. Use the same pending
        pickup rules as collect_by_count. Count confirmed
        main-inventory gains for item_id, including a pickup that exceeds
        count. Each attempt requires a finite positive timeout. Exceptions
        carry known collection_progress.

        Pass tool_chest or tool_chests to enable the same shortage refills as
        collect_by_count. Pass storage to free space as in collect_targets.
        """
        self._require_inventory_enabled()
        joined(self._live.block_collector)
        if timeout is None or not 0 < timeout < inf:
            raise ValueError("collection timeout must be finite and positive")
        return await self._live.block_collector.collect_vein_by_count(
            self, seed, item_id=item_id, count=count, max_blocks=max_blocks, max_distance=max_distance,
            flood_radius=flood_radius, ticks=ticks, search_radius=search_radius, timeout=timeout,
            tool_chest=tool_chest, tool_chests=tool_chests, storage=storage,
            rules=_collection_rules(rules, search_radius),
        )

    async def collect_mixed_targets(
        self, targets: Iterable[tuple[int, int, int] | EntityState], *, count: int | None = None,
        ticks: int = 160, search_radius: int = 8, timeout: float = 15,
        rules: NavigationRules | None = None,
    ) -> MixedCollectionBatch:
        """Collect block coordinates and observed item actors in the supplied order.

        Optional rules replace search_radius for block and pickup routes and must
        disable route edits and passage actions.

        At admission, a drop snapshot's two IDs select the current observed item.
        Each subsequent pickup is bound to that instance. The batch stops at
        the first unsuccessful target or unconfirmed mining release. Exceptions
        carry known collection_progress.
        """
        self._require_inventory_enabled()
        return await joined(self._live.block_collector).collect_mixed_targets(
            targets, count=count, ticks=ticks, search_radius=search_radius, timeout=timeout,
            rules=_collection_rules(rules, search_radius),
        )

    def _ordinary_mining_effects(self) -> tuple[tuple[PlayerEffect, ...], bool] | None:
        state = self._live.player_state
        if self._ordinary_survival_actions_supported() and self.game_mode == GameType.SURVIVAL and state is not None:
            return state.mining_effects()
        return None

    def best_harvest_tool(
        self, position: tuple[int, int, int], *, require_harvest: bool = True, requested_drop_id: int | None = None,
        prefer_held_on_tie: bool = False,
    ) -> HarvestTool | None:
        """Rank vanilla tools for the observed block without sending packets.

        By default only tools that can harvest the block are eligible. Pass
        require_harvest=False to rank ordinary breaking progress, including
        choices that yield no drop. Pickaxes, axes, shovels, hoes and shears
        receive the Efficiency I–V bonus where their base speed exceeds bare
        hands. The returned speed_multiplier is the base speed.
        With confirmed dry, grounded survival input and Haste I, retain the
        observed eligible held tool if it and the best tool both break on the
        first tick under the known vanilla rules.
        Pass prefer_held_on_tie=True to prefer a confirmed held stack when
        its effective score and harvest eligibility tie the best choice. With
        no observed effects, it also retains a qualifying iron shovel on dirt
        when both iron shovels can break the observed block on the first tick
        in confirmed dry, grounded survival.
        A requested_drop_id must be a current session item ID. It restricts
        selection to tools supported for that drop from the observed block and
        requires require_harvest=True and prefer_held_on_tie=False.
        Bare hands have item_name=None. An absent candidate, unknown block or
        drop combination, or protocol other than 2225 returns None.
        """
        self._require_inventory_enabled()
        if requested_drop_id is not None and not require_harvest:
            raise ValueError("requested_drop_id requires require_harvest=True")
        if requested_drop_id is not None and prefer_held_on_tie:
            raise ValueError("prefer_held_on_tie requires requested_drop_id=None")
        return joined(self._live.harvest_tools).best(
            position, require_harvest=require_harvest, requested_drop_id=requested_drop_id,
            prefer_held_on_tie=prefer_held_on_tie,
        )

    async def equip_harvest_tool(
        self, position: tuple[int, int, int], *, timeout: float = 15, require_harvest: bool = True,
        requested_drop_id: int | None = None, prefer_held_on_tie: bool = False,
    ) -> HarvestTool | None:
        """Select the best tool or an empty hand for the observed block.

        The ranking and options are the same as for
        best_harvest_tool. Await inventory transfers if needed and close any
        inventory screen opened for the transfer. The returned slot is the
        requested hotbar slot.
        An ordinary selection already confirmed with the same stack sends no
        equipment packet.
        Return None when no candidate or usable slot is known. A changed stack
        or a rejected or unconfirmed transfer raises RuntimeError, except that
        a requested drop returns None when the observed target or tool changes
        before a write or while finalizing the selection. An invalidated write
        is skipped. Any already confirmed transfer remains applied. Each server
        wait uses timeout.
        """
        self._require_inventory_enabled()
        if requested_drop_id is not None and not require_harvest:
            raise ValueError("requested_drop_id requires require_harvest=True")
        if requested_drop_id is not None and prefer_held_on_tie:
            raise ValueError("prefer_held_on_tie requires requested_drop_id=None")
        return await joined(self._live.harvest_tools).equip(
            position, timeout=timeout, require_harvest=require_harvest,
            requested_drop_id=requested_drop_id, strict_drop=True, _keep_equipped=True,
            prefer_held_on_tie=prefer_held_on_tie,
        )

    async def place_against(
        self, against: BlockUpdate | BlockObservation, *, face: int = 1,
        slot: int = 0, click_pos: tuple[float, float, float] | None = None,
    ) -> int:
        self._require_inventory_enabled()
        return await joined(self._live.blocks).place_against(against, face=face, slot=slot, click_pos=click_pos)
