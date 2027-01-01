"""Entity Access for the joined player."""

from collections.abc import Callable, Mapping, Sequence
from typing import Literal
from uuid import UUID


from ._navigation_attempt import NavigationRouteView
from .navigation import NavigationRules, _collection_rules
from .authentication import (
    _OnlineIdentity,
)
from .entity_state import (
    ActorEquipmentSnapshot, EntityActorEvent, EntityAttributeUpdate, EntityCriticalEffect,
    EntityCriticalEffectKind, EntityCursorResult, EntityEffectUpdate, EntityGeometry, EntityHealthEvent,
    EntityHealthEventKind, EntityLifecycleEvent, EntityMetadataUpdate, EntityMetadataValue, EntityMovement,
    EntityMovementUpdate, EntitySpawn, EntityState, EntitySwing, EntityVisibleEffectUpdate, ItemPickup,
    NavigationTarget, PlayerEquipmentSnapshot, PlayerListChange, PlayerListEntry, PlayerMembershipEvent,
    ShieldBlockEvent, VehicleLink, VehicleLinkChange,
)
from .entities import PendingItemPickup
from .expression import skin_packet
from .skin import PlayerSkinSnapshot, Skin
from .trading import TradeManyResult, TradeOffers


from ._drop_attempt import collect_observed_drop
from ._bot_features import joined
from ._bot_scope import _scope_subscription

class EntityAccess:
    @property
    def observed_players(self) -> tuple[PlayerListEntry, ...]:
        """Snapshot this session's server player list, including entries beyond entity visibility."""
        return tuple(joined(self._live.entities).roster.members.values())

    def observed_player_equipment(self, runtime_id: int) -> PlayerEquipmentSnapshot | None:
        """Read the latest equipment snapshot for a visible remote player."""
        return joined(self._live.entities).actors.player_equipment(runtime_id)

    async def wait_for_player_equipment_change(
        self, runtime_id: int, *, timeout: float | None = 15,
    ) -> PlayerEquipmentSnapshot:
        """Wait for the next equipment change on the current visible player instance."""
        return await joined(self._live.entities).equipment_events.wait(runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_player_equipment_changes(
        self, callback: Callable[[PlayerEquipmentSnapshot], None], *, runtime_id: int,
    ) -> Callable[[], None]:
        """Observe changes to a visible remote player's equipment via a synchronous callback.

        Returns an idempotent unsubscribe function. The subscription ends when
        the current player instance leaves view, the dimension changes, or the session ends.
        """
        return joined(self._live.entities).equipment_events.subscribe(callback, runtime_id=runtime_id)

    def observed_actor_equipment(self, runtime_id: int) -> ActorEquipmentSnapshot | None:
        """Read the latest equipment snapshot for a tracked non-player actor, if reported."""
        return joined(self._live.entities).actors.actor_equipment(runtime_id)

    async def wait_for_actor_equipment_change(
        self, runtime_id: int, *, timeout: float | None = 15,
    ) -> ActorEquipmentSnapshot:
        """Wait for the next equipment report that changes the current non-player actor's snapshot."""
        return await joined(self._live.entities).actor_equipment_events.wait(runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_actor_equipment_changes(
        self, callback: Callable[[ActorEquipmentSnapshot], None], *, runtime_id: int,
    ) -> Callable[[], None]:
        """Observe future equipment changes via a synchronous callback.

        The subscription can start before the first report. It ends when this
        non-player instance leaves view or is replaced, the dimension changes,
        or the connection ends. Returns an idempotent unsubscribe function.
        """
        return joined(self._live.entities).actor_equipment_events.subscribe(callback, runtime_id=runtime_id)

    async def wait_for_player_list_update(
        self, *, action: Literal["add", "remove"] | None = None,
        player_uuid: UUID | None = None, timeout: float = 15,
    ) -> tuple[PlayerListChange, ...]:
        """Return matching entries from the next player-list packet dispatched after the wait starts."""
        return await joined(self._live.entities).roster.wait_for_update(
            action=action, player_uuid=player_uuid, timeout=timeout,
        )

    @_scope_subscription
    def subscribe_player_list_updates(
        self, callback: Callable[[tuple[PlayerListChange, ...]], None], *,
        action: Literal["add", "remove"] | None = None, player_uuid: UUID | None = None,
    ) -> Callable[[], None]:
        """Call back with matching changes in packet order after each live roster update.

        Returns an idempotent unsubscribe function for the synchronous callback.
        The subscription ends with the current session.
        """
        return joined(self._live.entities).roster.subscribe(callback, action=action, player_uuid=player_uuid)

    @_scope_subscription
    def subscribe_player_membership(
        self, callback: Callable[[PlayerMembershipEvent], None], *, player_uuid: UUID | None = None,
    ) -> Callable[[], None]:
        """Observe future joins and departures on the server's player list.

        The synchronous callback receives the joined or last departed member
        snapshot after the entry and its visible actor associations are applied.
        The optional UUID filter also matches future rejoins. Returns an
        idempotent unsubscribe function. The subscription ends with the session.
        """
        return joined(self._live.entities).roster.membership.subscribe(callback, kind=player_uuid)

    async def wait_for_player_skin_update(
        self, player_uuid: UUID, *, timeout: float | None = 15,
    ) -> PlayerSkinSnapshot | None:
        """Return the skin from the next live update applied to this listed UUID."""
        entry = await joined(self._live.entities).roster.skins.wait(kind=player_uuid, timeout=timeout)
        return entry.skin

    @_scope_subscription
    def subscribe_player_skin_updates(
        self, callback: Callable[[PlayerListEntry], None], *, player_uuid: UUID | None = None,
    ) -> Callable[[], None]:
        """Call back with the updated roster entry after each live skin packet for a listed UUID.

        Returns an idempotent unsubscribe function for the synchronous callback.
        The subscription ends with the current session.
        """
        return joined(self._live.entities).roster.skins.subscribe(callback, kind=player_uuid)

    @_scope_subscription
    def subscribe_player_changes(
        self, callback: Callable[[PlayerListEntry], None], *, uuid: UUID | None = None,
    ) -> Callable[[], None]:
        """Observe changed snapshots for members already on this session's roster.

        The synchronous callback receives the applied member snapshot in wire
        order. Initial adds, removals, and unchanged entries emit no snapshots.
        An optional UUID filter also matches future reentries. The returned
        unsubscribe function is idempotent and the subscription ends with
        the session.
        """
        return joined(self._live.entities).roster.changes.subscribe(callback, kind=uuid)

    @property
    def observed_entities(self) -> tuple[EntityState, ...]:
        """Server-observed actors, including other players; not a complete world scan."""
        return joined(self._live.entities).snapshot()

    def observed_entity_metadata(self, runtime_id: int) -> Mapping[int, EntityMetadataValue] | None:
        """Return the current remote actor's immutable metadata, or None if it is unconfirmed."""
        return None if self._live.entities is None else self._live.entities.actors.observed_entity_metadata(runtime_id)

    def observed_entity_geometry(self, runtime_id: int) -> EntityGeometry | None:
        """Read a current remote entity's pose, reported dimensions, feet and supported box without sending packets."""
        if self._live.entities is None or self._live.blocks is None:
            return None
        return self._live.entities.actors.observed_entity_geometry(runtime_id, self._live.blocks)

    def observed_navigation_target(self, runtime_id: int) -> NavigationTarget | None:
        """Read an observed remote actor with verified navigation feet without sending packets."""
        return None if self._live.entities is None else self._live.entities.actors.observed_navigation_target(runtime_id)

    @_scope_subscription
    def subscribe_entity_metadata_updates(
        self, callback: Callable[[EntityMetadataUpdate], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Call back once per live SetActorData report after applying the packet.

        A runtime filter binds the current remote actor instance. Unfiltered
        subscriptions continue across dimensions. The returned function is
        idempotent and the subscription ends with the session.
        """
        return joined(self._live.entities).metadata_events.subscribe(callback, runtime_id=runtime_id)

    @_scope_subscription
    def subscribe_entity_lifecycle(self, callback: Callable[[EntityLifecycleEvent], None]) -> Callable[[], None]:
        """Observe future entries and departures of visible remote actors in this session.

        The callback runs synchronously after the packet updates the cache and
        receives an immutable snapshot. The returned unsubscribe function is
        idempotent. The subscription continues across dimension changes.
        """
        return joined(self._live.entities).subscribe_entity_lifecycle(callback)

    @_scope_subscription
    def subscribe_entity_glides(self, callback: Callable[[EntityState], None]) -> Callable[[], None]:
        """Observe glide starts by visible remote players during this session.

        Each callback receives the immutable snapshot at a server-reported change
        from non-gliding to gliding. The first known flag for each visible instance
        establishes its initial state. The returned function unsubscribes and can
        be called repeatedly.
        """
        return joined(self._live.entities).glides.subscribe(callback)

    @_scope_subscription
    def subscribe_entity_crouch_changes(
        self, callback: Callable[[EntityState], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe changes to the reported sneaking flag of visible remote players.

        Callbacks receive the immutable snapshot after each change between known
        flag values. A runtime filter binds the current player instance. The
        returned function unsubscribes and can be called repeatedly.
        """
        return joined(self._live.entities).crouch_events.subscribe(callback, runtime_id=runtime_id)

    async def wait_for_entity_crouch_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Wait for the next change between known sneaking flag values.

        The result is the updated snapshot. A runtime filter binds the current
        remote player instance. Use ``timeout=None`` to wait without a deadline.
        """
        return await joined(self._live.entities).crouch_events.wait(runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_sleep_changes(
        self, callback: Callable[[EntityState], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe changes between known sleeping flag values for visible remote players.

        The callback receives the updated immutable snapshot. A runtime filter
        binds the current player instance. The returned unsubscribe function is
        idempotent.
        """
        return joined(self._live.entities).sleep_events.subscribe(callback, runtime_id=runtime_id)

    async def wait_for_entity_sleep_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Wait for the next change between known sleeping flag values.

        The result is the updated snapshot. A runtime filter binds the current
        remote player instance. Use ``timeout=None`` to wait without a deadline.
        """
        return await joined(self._live.entities).sleep_events.wait(runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_item_use_changes(
        self, callback: Callable[[EntityState], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe reported item-use starts and stops for visible remote players.

        The synchronous callback receives the updated immutable snapshot on
        changes between known values. A runtime filter binds the current
        player instance. The returned unsubscribe function is idempotent.
        """
        return joined(self._live.entities).item_use_events.subscribe(callback, runtime_id=runtime_id)

    async def wait_for_entity_item_use_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Wait for the next reported start or stop of a remote player's item use.

        The result is the updated snapshot. A runtime filter binds the current
        player instance. Use ``timeout=None`` to wait without a deadline.
        """
        return await joined(self._live.entities).item_use_events.wait(runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_name_tag_changes(
        self, callback: Callable[[EntityState], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe live name tag reports that change a visible remote entity's snapshot.

        The callback receives the updated immutable snapshot. A runtime filter
        binds the current entity instance. The returned unsubscribe is idempotent.
        """
        return joined(self._live.entities).name_tag_events.subscribe(callback, runtime_id=runtime_id)

    async def wait_for_entity_name_tag_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Wait for the next live name tag report that changes the snapshot."""
        return await joined(self._live.entities).name_tag_events.wait(runtime_id=runtime_id, timeout=timeout)

    def entity_at_cursor(self, *, max_distance: float = 3.5,
                         source: Literal["head", "input"] = "head") -> EntityCursorResult:
        """Read the first supported target on the ordinary player's current view ray.

        The default head source requires an observed grounded head pose.
        Explicit input traces the current ordinary client input eye, not an
        assertion that the two references or official client selection agree.
        Eligibility uses the nominal box and the integer part of the finite,
        nonnegative range. The returned distance is to the expanded box.
        Equal entity distances use ascending runtime ID. For ordinary 2259
        vanilla living actors without a verified selection box, a current
        raw pose and reported dimensions may bound uncertainty locally using
        a conservative estimate, never a selectable hitbox. Unresolved
        overlapping geometry, unbounded uncertainty, or coincident block
        entries yield unknown. This query sends no packets.
        """
        entities, movement, blocks = self._live.entities, self._live.movement, self._live.blocks
        joined(entities, movement, blocks)
        if source == "head":
            pose = movement._entity_cursor_pose()
        elif source == "input":
            pose = movement._entity_input_cursor_pose()
        else:
            raise ValueError("source must be 'head' or 'input'")
        if self._live.player_state is not None and self._live.player_state.abilities.flying is True:
            pose = None
        return entities.actors.entity_at_cursor(pose, blocks, max_distance)

    def nearest_player(self, match: Callable[[EntityState], bool] | None = None) -> EntityState | None:
        """Return the nearest observed remote player matching an optional predicate.

        Rank from predicted local feet. Return None without a current origin or match.
        """
        joined(self._live.entities, self._live.movement)
        return self._live.entities.actors.nearest_player(self._live.movement.nearby_origin, match)

    def nearest_entity(self, match: Callable[[EntityState], bool] | None = None) -> EntityState | None:
        """Return the nearest observed entity in the current dimension, excluding yourself.

        Compare from predicted local feet to observed remote player feet or
        the reported position of other actors. A tie uses the smaller unique ID.
        An optional synchronous predicate receives each eligible snapshot.
        Return None if the local feet position is unknown or there is no match.
        This query sends no packets.
        """
        if self._live.entities is None or self._live.movement is None:
            return None
        return self._live.entities.actors.nearest_entity(self._live.movement.nearby_origin, match)

    @property
    def observed_drops(self) -> tuple[EntityState, ...]:
        """Dropped items visible on this player stream, not all world drops."""
        return joined(self._live.entities).drops()

    async def attack_entity(
        self, runtime_id: int, *, hit_height: float = 0.5, attack_guard: Callable[[], bool] | None = None,
    ) -> None:
        """Submit a held-item attack; server damage or removal must be observed separately."""
        self._require_inventory_enabled()
        joined(self._live.entities, self._live.movement, self._live.inventory)
        if attack_guard is not None and not callable(attack_guard):
            raise TypeError("attack_guard must be callable")

        def admit(slot, item):
            if attack_guard() is not True:
                raise RuntimeError("attack guard refused submission")

        await self._live.entities.attack(self._live.movement, self._live.inventory, runtime_id,
                                         hit_height=hit_height, _before_send=admit if attack_guard is not None else None)

    async def swing(self, source: str = "NONE", *, hand: Literal["mainhand", "offhand"] = "mainhand") -> None:
        """Submit a swing animation for the selected hand, then return None.

        Offhand requires a protocol with an animation hand slot. Server
        acceptance and broadcasting are separate observations.
        """
        await joined(self._live.entities).swing(self.player_id, source, hand=hand)

    async def animate(self, action_name: str, data: float = 0.0) -> None:
        """Submit a protocol-supported animation for this player."""
        await joined(self._live.entities).animate(self.player_id, action_name, data)

    async def missed_swing(self) -> int:
        """Left-click air; return the submitted input tick, not BDS acceptance."""
        return await joined(self._live.movement).missed_swing()

    async def emote(self, piece_id: str, mute_chat: bool = False) -> None:
        """Submit this player's emote and its requested chat preference."""
        session = self._session
        if session is None or session.player_id is None:
            raise RuntimeError("player has not joined")
        identity = session.identity
        xuid = identity._xuid if isinstance(identity, _OnlineIdentity) else ""
        binding = self.protocol.binding
        await session.packets.send(binding.EmotePacket(
            runtime_id=session.player_id, piece_id=piece_id, emote_ticks=0,
            xuid=xuid, platform_id="", flags=int(binding.EmotePacket.Flags.MUTE_EMOTE_CHAT) if mute_chat else 0,
        ))

    async def change_skin(self, skin_id: str | Skin, rgba: Sequence[int] | None = None) -> None:
        """Submit a classic Skin or a string ID with an optional solid RGBA color."""
        session = self._session
        if session is None or session.player_uuid is None:
            raise RuntimeError("player has not joined")
        await session.packets.send(skin_packet(self.protocol.binding, session.player_uuid, skin_id, rgba))

    async def interact_entity(self, runtime_id: int, *, hit_height: float = 0.5) -> None:
        """Submit a right-click on an actor; observe server events to confirm its effect."""
        self._require_inventory_enabled()
        joined(self._live.entities, self._live.movement, self._live.inventory)
        await self._live.entities.interact(self._live.movement, self._live.inventory, runtime_id,
                                      hit_height=hit_height)

    async def interact_entity_at(self, runtime_id: int, position: tuple[float, float, float]) -> None:
        """Submit one main-hand interaction on a visible actor at a finite world point.

        Raises LookupError if the target is unknown or its instance changes before
        submission. The action leaves aim unchanged and returns after submission.
        """
        self._require_inventory_enabled()
        joined(self._live.entities, self._live.movement, self._live.inventory)
        await self._live.entities.interact_at(self._live.movement, self._live.inventory, runtime_id, position)

    @property
    def vehicle(self) -> VehicleLink | None:
        """The local player's current ride link as reported by the server."""
        return joined(self._live.entities).vehicle()

    @property
    def vehicle_links(self) -> tuple[VehicleLink, ...]:
        """Independent snapshots of all ride links observed by this player."""
        return joined(self._live.entities).vehicle_links()

    @_scope_subscription
    def subscribe_vehicle_links(
        self, callback: Callable[[VehicleLinkChange], None], *,
        rider_entity_id: int | None = None, vehicle_entity_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe future ride transitions and return an unsubscribe function.

        Filters use server unique IDs. A vehicle filter matches either side of
        a transition. Link packets have reason `link`; cache invalidations
        have reason `unobserved`. One synchronous callback runs per change.
        """
        return joined(self._live.entities).subscribe_vehicle_links(
            callback, rider_entity_id=rider_entity_id, vehicle_entity_id=vehicle_entity_id,
        )

    async def mount(self, runtime_id: int) -> None:
        """Submit a right-click on an observed vehicle; watch its link to confirm seating."""
        self._require_inventory_enabled()
        joined(self._live.entities, self._live.movement, self._live.inventory)
        await self._live.entities.mount(self._live.movement, self._live.inventory, runtime_id)

    async def dismount(self) -> None:
        """Submit a dismount from the known vehicle; observe `vehicle` for the result."""
        await joined(self._live.entities).dismount()

    async def set_boat_input(self, *, forward: bool = False, turn: Literal["left", "right"] | None = None) -> None:
        """Hold paddle controls on the scheduled input frames for an observed boat driver.

        The default releases both inputs without clearing the observed seat. A seat
        or dimension change discards held controls. Ground input resumes from a
        current server-observed player position. Return after setting input for
        subsequent frames. Observe boat motion separately to confirm the effect.
        """
        await joined(self._live.movement).set_boat_input(forward=forward, turn=turn)

    async def set_horse_input(
        self, direction: Literal["forward", "backward"] | None = None, *,
        strafe: Literal["left", "right"] | None = None,
    ) -> None:
        """Hold full-strength riding input for an observed horse, donkey, or mule on protocol 2225.

        The local player must occupy the driver's seat of a tamed, saddled
        adult mount. Both axes are relative to the current view, which the call
        leaves in place. Each call replaces both axes. Omit both to release
        them while still mounted. Losing the seat or saddle discards both.
        The call sets future input. Observe the horse to confirm its motion.
        """
        await joined(self._live.movement).set_horse_input(direction, strafe=strafe)

    @property
    def trade_offers(self) -> TradeOffers | None:
        """Return the current trade window's latest server quote, or None if unavailable."""
        self._require_inventory_enabled()
        trading = self._live.trading
        return None if trading is None else trading.current_offers

    async def open_trade(self, runtime_id: int, *, timeout: float = 15) -> TradeOffers:
        """Interact with an observed actor and return its server-issued trade offers."""
        self._require_inventory_enabled()
        return await joined(self._live.trading).open(runtime_id, timeout=timeout)

    async def execute_trade(self, recipe_net_id: int, destination_slot: int, *, timeout: float = 15):
        """Submit a quoted villager exchange and await the matching server response."""
        self._require_inventory_enabled()
        return await joined(self._live.trading).exchange(recipe_net_id, destination_slot, timeout=timeout)

    async def trade_many(self, recipe_net_id: int, count: int, *, timeout: float = 15) -> TradeManyResult:
        """Attempt up to count exchanges for the current quote in the open trade window.

        The operation stays in that window. The result counts confirmed trades
        and records partial staging. An interruption can attach known progress
        to the original exception as trade_progress.
        """
        self._require_inventory_enabled()
        return await joined(self._live.trading).trade_many(recipe_net_id, count, timeout=timeout)

    async def stage_trade_ingredient(
        self, source_slot: int, amount: int, *, ingredient: int = 1,
        timeout: float = 15,
    ):
        """Place an inventory stack into an open trade input; await BDS's response."""
        self._require_inventory_enabled()
        return await joined(self._live.trading).stage_ingredient(
            source_slot, amount, ingredient=ingredient, timeout=timeout
        )

    async def unstage_trade_ingredient(
        self, destination_slot: int, *, ingredient: int = 1, timeout: float = 15
    ):
        """Return a staged trade input to inventory; await the BDS stack response."""
        self._require_inventory_enabled()
        return await joined(self._live.trading).unstage_ingredient(
            destination_slot, ingredient=ingredient, timeout=timeout
        )

    async def collect_drop(
        self, runtime_id: int | EntityState | PendingItemPickup, *, ticks: int = 120, timeout: float = 15,
        rules: NavigationRules | None = None,
        route_guard: Callable[[NavigationRouteView], bool] | None = None, park_timeout: float | None = None,
    ) -> ItemPickup:
        """Approach the observed drop and confirm the matching own pickup.

        The terrain-aware approach uses standard movement without edits or passage actions.
        Supply rules to customize movement and search limits.
        A pending pickup or item snapshot binds its original actor instance.
        A runtime ID binds the actor visible at entry. The returned Take
        contains the item snapshot. Inventory income needs separate evidence.

        When the follow's input release has already started, allow it to finish
        within timeout. On failure, PickupProgress.from_error(error) exposes
        the bound target, any matching Take, route reports and release state.
        Before any input, park_timeout can limit the wait for a Take after
        a failed search for a grounded drop or, with swimming disabled, an
        unsupported drop observed in still water below the starting feet.
        The original timeout bounds search, active approaches and release.
        The synchronous guard receives a NavigationRouteView with empty nodes while tracking directly.
        """
        joined(self._live.entities, self._live.movement)
        return await collect_observed_drop(
            self._live.entities, self._live.movement, runtime_id, self.player_id, ticks=ticks, timeout=timeout, blocks=self._live.blocks,
            route_guard=route_guard, park_timeout=park_timeout,
            rules=None if rules is None else _collection_rules(rules),
        )

    async def wait_for_item_drop(self, timeout: float = 15) -> EntityState:
        """Observe the next item actor spawn sent by the server."""
        return await joined(self._live.entities).wait_for_item_drop(timeout)

    @_scope_subscription
    def subscribe_item_pickups(self, callback: Callable[[ItemPickup], None]) -> Callable[[], None]:
        """Observe each server Take, including Takes without a known item.

        Compare by identity with a pending pickup's take to bind the actor.
        A Take does not confirm a corresponding inventory gain.
        """
        return joined(self._live.entities).pickups.subscribe(callback)

    async def wait_for_item_pickup(
        self, *, item_runtime_id: int | None = None, collector_runtime_id: int | None = None,
        item_entity_id: int | None = None, collector_entity_id: int | None = None, timeout: float = 15,
    ) -> ItemPickup:
        """Wait for the next server-reported item pickup matching the supplied IDs."""
        return await joined(self._live.entities).wait_for_item_pickup(
            item_runtime_id=item_runtime_id, collector_runtime_id=collector_runtime_id,
            item_entity_id=item_entity_id, collector_entity_id=collector_entity_id, timeout=timeout,
        )

    async def wait_for_entity_spawn(
        self, *, actor_type: str | None = None, timeout: float = 15
    ) -> EntitySpawn:
        """Wait for the next matching AddActorPacket.

        Passing actor_type="minecraft:painting" also accepts AddPaintingPacket (22).
        Visible paintings are available through observed_entities independently of this wait.
        """
        return await joined(self._live.entities).wait_for_spawn(actor_type=actor_type, timeout=timeout)

    async def wait_for_entity_removal(self, entity_id: int, *, timeout: float = 15) -> None:
        """Observe the server removing the actor with this unique ID from view."""
        await joined(self._live.entities).wait_for_removal(entity_id, timeout=timeout)

    async def wait_for_entity_swing(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntitySwing:
        """Wait for the next server swing in the current dimension.

        A runtime filter binds the current entity instance or the local player.
        An unfiltered wait can return a swing without an observed entity.
        """
        return await joined(self._live.entities).swing_events.wait(runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_shield_blocks(
        self, callback: Callable[[ShieldBlockEvent], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe server-reported shield blocks by the local player or a tracked remote player."""
        return joined(self._live.entities).shield_block_events.subscribe(callback, runtime_id=runtime_id)

    async def wait_for_shield_block(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> ShieldBlockEvent:
        """Wait for the next shield block by the local player or a tracked remote player."""
        return await joined(self._live.entities).shield_block_events.wait(runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_swings(
        self, callback: Callable[[EntitySwing], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe received swings and return an idempotent unsubscribe function.

        A runtime-filtered subscription ends when its instance leaves view or the
        dimension changes. Unfiltered subscriptions continue for the session.
        """
        return joined(self._live.entities).swing_events.subscribe(callback, runtime_id=runtime_id)

    async def wait_for_entity_critical_effect(
        self, *, kind: EntityCriticalEffectKind | None = None, runtime_id: int | None = None,
        timeout: float | None = 15,
    ) -> EntityCriticalEffect:
        """Wait for the next matching server critical-hit visual in the current dimension.

        A runtime filter binds the current entity instance or the local player.
        Without that filter, the visual can refer to an unobserved actor.
        """
        return await joined(self._live.entities).critical_effect_events.wait(kind=kind, runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_critical_effects(
        self, callback: Callable[[EntityCriticalEffect], None], *,
        kind: EntityCriticalEffectKind | None = None, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Deliver critical-hit visuals to a synchronous callback and return an idempotent unsubscribe function.

        A runtime-filtered subscription ends when the actor leaves view, its
        identity changes, or the dimension changes. Other subscriptions last
        until the session ends or they are unsubscribed.
        """
        return joined(self._live.entities).critical_effect_events.subscribe(callback, kind=kind, runtime_id=runtime_id)

    async def wait_for_entity_health_event(
        self, *, kind: EntityHealthEventKind | None = None, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityHealthEvent:
        """Wait for the next received hurt or death of a tracked remote entity.

        A runtime filter binds the current instance. This wait ends if that
        instance leaves view, the dimension changes, or the connection closes.
        """
        return await joined(self._live.entities).health_events.wait(kind=kind, runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_health_events(
        self, callback: Callable[[EntityHealthEvent], None], *,
        kind: EntityHealthEventKind | None = None, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe received hurt and death events and return an idempotent unsubscribe function.

        The callback is synchronous. A runtime-filtered subscription ends
        when that instance leaves view or the dimension changes.
        """
        return joined(self._live.entities).health_events.subscribe(callback, kind=kind, runtime_id=runtime_id)

    async def wait_for_entity_actor_event(
        self, *, runtime_id: int | None = None, event_id: int | None = None, timeout: float | None = 15,
    ) -> EntityActorEvent:
        """Wait for the next matching actor event from a tracked remote entity.

        A runtime filter binds the current instance. This wait ends if that
        instance leaves view, the dimension changes, or the connection closes.
        """
        return await joined(self._live.entities).actor_events.wait(runtime_id=runtime_id, kind=event_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_actor_events(
        self, callback: Callable[[EntityActorEvent], None], *, runtime_id: int | None = None,
        event_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe matching actor events and return an idempotent unsubscribe function.

        The callback is synchronous. A runtime-filtered subscription ends
        when that instance leaves view or the dimension changes.
        """
        return joined(self._live.entities).actor_events.subscribe(callback, runtime_id=runtime_id, kind=event_id)

    async def wait_for_entity_attribute_update(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityAttributeUpdate:
        """Wait for the next attribute packet applied to a tracked remote entity.

        A runtime filter binds the current instance. This wait ends if that
        instance leaves view, the dimension changes, or the connection closes.
        """
        return await joined(self._live.entities).attribute_events.wait(runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_attribute_updates(
        self, callback: Callable[[EntityAttributeUpdate], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe received attribute updates and return an idempotent unsubscribe function.

        The callback is synchronous. A runtime-filtered subscription ends
        when that instance leaves view or the dimension changes.
        """
        return joined(self._live.entities).attribute_events.subscribe(callback, runtime_id=runtime_id)

    async def wait_for_entity_effect_update(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityEffectUpdate:
        """Wait for the next effect packet applied to a tracked remote entity.

        A runtime filter binds the current instance. This wait ends if that
        instance leaves view, the dimension changes, or the connection closes.
        """
        return await joined(self._live.entities).effect_events.wait(runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_effect_updates(
        self, callback: Callable[[EntityEffectUpdate], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe received effect updates and return an idempotent unsubscribe function.

        The callback is synchronous. A runtime-filtered subscription ends
        when that instance leaves view or the dimension changes.
        """
        return joined(self._live.entities).effect_events.subscribe(callback, runtime_id=runtime_id)

    @_scope_subscription
    def subscribe_entity_visible_effect_changes(
        self, callback: Callable[[EntityVisibleEffectUpdate], None], *, runtime_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe future visual-effect metadata changes for tracked remote entities."""
        return joined(self._live.entities).visible_effect_events.subscribe(callback, runtime_id=runtime_id)

    async def wait_for_entity_visible_effect_change(
        self, *, runtime_id: int | None = None, timeout: float | None = 15,
    ) -> EntityVisibleEffectUpdate:
        """Wait for the next matching visual-effect metadata change."""
        return await joined(self._live.entities).visible_effect_events.wait(runtime_id=runtime_id, timeout=timeout)

    @_scope_subscription
    def subscribe_entity_movement(self, callback: Callable[[EntityMovementUpdate], None]) -> Callable[[], None]:
        """Observe future movement packets for visible remote entities during this session.

        The synchronous callback receives an immutable update after the cache is
        updated. The returned unsubscribe function is idempotent. Subscriptions
        continue across dimension changes and entity replacement.
        """
        return joined(self._live.entities).subscribe_entity_movement(callback)

    async def wait_for_entity_movement(
        self, runtime_id: int, *, timeout: float = 15
    ) -> EntityMovement:
        """Observe one actor movement event, not a continuously tracked position."""
        return await joined(self._live.entities).wait_for_movement(runtime_id, timeout=timeout)

    async def wait_for_entity_movement_matching(
        self, runtime_id: int, predicate: Callable[[EntityState], bool], *,
        entity_id: int | None = None, timeout: float | None = 15,
    ) -> EntityState:
        """Return the first snapshot of a visible entity that matches the synchronous predicate.

        The current snapshot is checked first, followed by each server movement
        update in packet order. Pass the entity's unique ID to verify the runtime
        ID binding. The wait ends when the entity leaves view or is replaced,
        the dimension changes, or the session ends.
        """
        return await joined(self._live.entities).wait_for_movement_matching(
            runtime_id, predicate, entity_id=entity_id, timeout=timeout,
        )
