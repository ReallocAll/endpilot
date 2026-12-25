"""Server-reported inventory slots needed by player item actions."""

import asyncio
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from itertools import count
from math import isfinite
from typing import Literal

from .data.v2225.armor_values import ARMOR_VALUES
from .protocol import _supports_feature


@dataclass(frozen=True, slots=True)
class HeldItemStack:
    """Immutable fields copied from a server-described item stack."""

    item_id: int
    count: int
    aux_value: int
    net_id: int | None
    block_runtime_id: int
    user_data_buffer: bytes


@dataclass(frozen=True, slots=True)
class HeldItemSnapshot:
    """The next input's selected slot, its observation, and any local count prediction."""

    slot: int
    selection_source: Literal["default", "local", "server"]
    observed_item: HeldItemStack | None
    predicted_count: int | None


@dataclass(frozen=True, slots=True)
class CursorObservation:
    """One server report for the inventory UI cursor. Count zero reports an empty cursor."""

    source: Literal["inventory_content", "inventory_slot", "item_stack_response"]
    count: int
    stack_net_id: int | None
    observed_item: HeldItemStack | None  # Present only for a full nonempty descriptor in this report.


@dataclass(frozen=True, slots=True)
class InventorySlotChange:
    """A main inventory slot's before and after descriptions at a server update boundary."""

    slot: int
    before: HeldItemStack | None
    after: HeldItemStack | None


type _EquipmentSlot = Literal["head", "chest", "legs", "feet", "offhand"]


@dataclass(frozen=True, slots=True)
class EquipmentSlotChange:
    """A change to a server-described armor or offhand slot."""

    slot: _EquipmentSlot
    before: HeldItemStack | None
    after: HeldItemStack | None


@dataclass(frozen=True, slots=True, eq=False)
class _InventorySlotObserver:
    slot: int | None
    callback: Callable[[InventorySlotChange], None]


@dataclass(frozen=True, slots=True, eq=False)
class _EquipmentSlotObserver:
    slot: _EquipmentSlot | None
    callback: Callable[[EquipmentSlotChange], None]


def _stack_snapshot(item) -> HeldItemStack | None:
    return None if item is None else HeldItemStack(
        int(item.id), int(item.stack_size), int(item.aux_value),
        None if item.net_id_variant is None else int(item.net_id_variant),
        int(item.block_runtime_id), bytes(item.user_data_buffer),
    )


_MAIN_INVENTORY_SIZE = 36
_PLAYER_CONTAINERS = ("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", "INVENTORY_CONTAINER", "HOTBAR_CONTAINER")
_CURSOR_CONTAINER = "CURSOR_CONTAINER"
_ARMOR_CONTAINER = "ARMOR_CONTAINER"
_OFFHAND_CONTAINER = "OFFHAND_CONTAINER"
_OFFHAND_REQUEST_SLOT = 1  # Inventory observations index the offhand at 0.
_ARMOR_SLOT_NAMES = ("head", "chest", "legs", "feet")
_EQUIPMENT_SLOT_NAMES = (*_ARMOR_SLOT_NAMES, "offhand")
_OFFHAND_EQUIPMENT_INDEX = len(_ARMOR_SLOT_NAMES)
_ARMOR_SUFFIXES = ("_helmet", "_chestplate", "_leggings", "_boots")
_DAMAGE_ARMOR_SLOTS = tuple((_ARMOR_CONTAINER, slot) for slot in range(len(_ARMOR_SLOT_NAMES)))
_DAMAGE_OFFHAND_SLOT = (_OFFHAND_CONTAINER, 0)


def _normal_armor_fits_slot(name: str | None, slot: int) -> bool:
    return name in ARMOR_VALUES and name.endswith(_ARMOR_SUFFIXES[slot])


def _armor_slot_index(slot: int | str) -> int:
    if isinstance(slot, str):
        if slot not in _ARMOR_SLOT_NAMES:
            raise ValueError("armor slot must be head, chest, legs or feet")
        slot = _ARMOR_SLOT_NAMES.index(slot)
    if not 0 <= slot < len(_ARMOR_SLOT_NAMES):
        raise ValueError("armor slot must be between 0 and 3")
    return slot


@dataclass(frozen=True, slots=True)
class _BlockTransferEndpoint:
    dimension: int | None
    layout: object
    slot: int
    local_slot: int
    half: tuple[int, int, int] | None
    possible_halves: frozenset[tuple[int, int, int]]
    window_only: bool = False
    ender_session: object | None = None
    ender_known: bool = False

    def same_ender_slot(self, other: "_BlockTransferEndpoint", *, allow_possible: bool = False) -> bool:
        return (self.ender_session is not None and self.ender_session is other.ender_session
                and self.slot == other.slot and (self.ender_known and other.ender_known
                                                 or allow_possible and (self.ender_known or other.ender_known)))

    def matches(self, other: "_BlockTransferEndpoint", *, allow_possible: bool = False) -> bool:
        if self.ender_known or other.ender_known:
            return self.same_ender_slot(other)
        if self.dimension != other.dimension:
            return False
        if self.layout is other.layout:
            return self.slot == other.slot
        if (self.window_only or other.window_only) and not allow_possible:
            return False
        if self.local_slot != other.local_slot:
            return False
        if self.half is not None and other.half is not None:
            return self.half == other.half
        return allow_possible and not self.possible_halves.isdisjoint(other.possible_halves)


@dataclass(frozen=True, slots=True)
class _CraftingGridEndpoint:
    # The request closures retain the window instance until its verdict.
    window_id: int
    slot: int
    personal: bool = field(default=False, compare=False)
    destroy: bool = field(default=False, compare=False)


# Tuple endpoints use None for main inventory, ARMOR_CONTAINER for armor, and the actor instance for entity slots.
_TransferEndpoint = tuple[object, int] | _BlockTransferEndpoint | _CraftingGridEndpoint


def _transfer_endpoints_match(first: _TransferEndpoint, second: _TransferEndpoint, *, allow_possible=False) -> bool:
    if isinstance(first, _BlockTransferEndpoint):
        return isinstance(second, _BlockTransferEndpoint) and (
            first.matches(second, allow_possible=allow_possible)
            or allow_possible and first.same_ender_slot(second, allow_possible=True)
        )
    return first == second


@dataclass(slots=True)
class _PendingStackRequest:
    reply: asyncio.Future
    apply: Callable
    endpoints: frozenset[_TransferEndpoint]
    range_step: bool
    on_unconfirmed: Callable[[], None] | None
    on_slot_observed: Callable[[_TransferEndpoint, object | None], None] | None
    checked_at_write: bool = False
    submitted: bool = False
    automatic_unequip: bool = False
    exact_offhand_take: bool = False
    exclusive_exchange: bool = False
    creative_armor: bool = False
    on_failed_submission: Callable[[], None] | None = None
    on_retired: Callable[[], None] | None = None
    superseded_by_main_inventory: Callable[[], bool] | None = None

    def has_failed_submission(self) -> bool:
        return (self.on_failed_submission is not None and self.submitted and self.reply.done()
                and not self.reply.cancelled() and self.reply.exception() is not None)

    def retain_uncertain_submission(self) -> bool:
        # Only the write hook establishes a possible submission for these endpoints.
        if not (self.checked_at_write and self.submitted):
            return False
        if self.on_failed_submission is not None:
            # A later verdict can disprove an observation for either endpoint.
            self.exclusive_exchange = True
            return True
        self.endpoints = frozenset(
            endpoint for endpoint in self.endpoints
            if isinstance(endpoint, _CraftingGridEndpoint) and endpoint.personal
        )
        return bool(self.endpoints)


class _InventoryMoveNotSubmitted(RuntimeError):
    pass


def _response_item(binding, previous, fallback, response_slot):
    """Apply a server slot correction without inventing a new item identity."""
    amount = int(response_slot.amount)
    if amount == 0:
        return binding.SerializedNetworkItemStackDescriptor(
            id=0, stack_size=0, aux_value=0, net_id_variant=None,
            block_runtime_id=0, user_data_buffer=b"",
        )
    item = previous if int(previous.id) != 0 else fallback
    net_id = response_slot.item_stack_net_id
    return binding.SerializedNetworkItemStackDescriptor(
        id=int(item.id), stack_size=amount, aux_value=int(item.aux_value),
        net_id_variant=int(net_id.raw_id) if net_id is not None else item.net_id_variant,
        block_runtime_id=int(item.block_runtime_id),
        user_data_buffer=item.user_data_buffer,
    )


def _correct_observed_item(binding, item, response_slot):
    """Correct a changed slot only when BDS identifies its observed stack."""
    if int(response_slot.amount) > 0:
        net_id = response_slot.item_stack_net_id
        if (item is None or int(item.id) == 0 or net_id is None
                or int(item.net_id_variant or 0) != int(net_id.raw_id)):
            return None
    return _response_item(binding, item, item, response_slot)


def _valid_transfer_stack(item) -> bool:
    if item is None:
        return False
    net_id = int(item.net_id_variant or 0)
    if not item.id:
        return item.stack_size == net_id == 0
    return 0 < item.stack_size <= 255 and net_id > 0


def _stack_id_in_use(item, other_slots) -> bool:
    if item is None or not item.id or not item.net_id_variant:
        return False
    return any(other is not None and other.id and other.net_id_variant == item.net_id_variant for other in other_slots)


def _receipt_slot(response, names, index: int, *, coerce_index: bool = False):
    """Return the unique correction for a physical slot in the allowed containers."""
    matches = [slot for group in response.containers or ()
               if group.full_container_name.name.name in names
               for slot in group.slots if (int(slot.slot) if coerce_index else slot.slot) == index]
    return matches[0] if len(matches) == 1 else None


def _exchange_receipt(response, names, index, *, required_name=None):
    matches = [(group, slot) for group in response.containers or ()
               if group.full_container_name.name.name in names
               for slot in group.slots if slot.slot == index or slot.requested_slot == index]
    if len(matches) != 1:
        return None
    group, slot = matches[0]
    if required_name is not None and group.full_container_name.name.name != required_name:
        return None
    if group.full_container_name.dynamic_id is not None or slot.slot != index or slot.requested_slot != index:
        return None
    net_id = 0 if slot.item_stack_net_id is None else int(slot.item_stack_net_id.raw_id)
    if (slot.amount > 0 and net_id > 0) or (slot.amount == 0 and net_id == 0):
        return slot
    return None


def _confirmed_move_amount(source, destination, source_receipt, destination_receipt, amount):
    if source_receipt is None or destination_receipt is None:
        return None
    moved = source.stack_size - source_receipt.amount
    if not 0 < moved <= amount or destination_receipt.amount - destination.stack_size != moved:
        return None
    source_id = int(source.net_id_variant)
    if source_receipt.amount and source_receipt.item_stack_net_id.raw_id != source_id:
        return None
    destination_id = int(destination_receipt.item_stack_net_id.raw_id)
    if destination.id:
        if destination_id != destination.net_id_variant:
            return None
    elif (destination_id == source_id) == bool(source_receipt.amount):
        # A whole move keeps its ID. A split needs a distinct ID for the new stack.
        return None
    return moved


def _single_cursor_receipt(response):
    groups = [group for group in response.containers or ()
              if group.full_container_name.name.name == _CURSOR_CONTAINER]
    if len(groups) != 1 or len(groups[0].slots) != 1:
        return None
    return _exchange_receipt(response, (_CURSOR_CONTAINER,), 0)


class Inventory:
    def __init__(self, packets, player_id: int, *, game_mode_generation: Callable[[], object] | None = None):
        self.packets = packets
        self.player_id = int(player_id)
        self._game_mode_generation = game_mode_generation or (lambda: None)
        self._slots = {}
        self._drop_origins = {}
        self._drop_key_counts: dict[int, int] = {}
        self._drop_key_lock = asyncio.Lock()
        self._armor_slots = {}
        self._window_armor_slots: dict[int, tuple[HeldItemStack, object]] = {}
        self._offhand_slot = None  # None means the server has not described this slot.
        self._last_cursor_observation: CursorObservation | None = None
        self._cursor_window: object | None = None
        self._cursor_item = None
        self._personal_inventory_refresh: asyncio.Future[None] | None = None
        self._damage_descriptors = {}
        self._next_request_id = -1
        self._selected_slot = 0
        # The last accepted equipment announcement for this slot.
        self._selected_equipment: HeldItemStack | None = None
        self._selection_source: Literal["default", "local", "server"] = "default"
        self._selection_revision = 0
        self._selection_order = count(1)
        self._applied_selection_order = 0
        self._selection_writes = 0
        self._events = {}
        self._changed = asyncio.Event()
        self._count_observation_gaps: set[int] = set()
        self._pending_requests = {}
        self._unconfirmed_transfer_slots: set[int] = set()
        # A swap or cursor move can leave a slot's identity unconfirmed.
        # All subsequent item-stack writes need fresh evidence for that slot.
        self._unconfirmed_swap_slots: set[_TransferEndpoint] = set()
        self._qa_requests = {}
        self._request_sends = set()
        self._request_stream_ended = False
        self._held_item_waiters: dict[asyncio.Future[HeldItemSnapshot], HeldItemSnapshot] = {}
        self._slot_observers: list[_InventorySlotObserver] = []
        self._verdict_before: dict[int, object | None] | None = None
        # Last accepted descriptions for event comparison, independent of write eligibility.
        self._equipment_observations: dict[int, HeldItemStack] = {}
        self._equipment_observers: list[_EquipmentSlotObserver] = []
        self._verdict_equipment_slots: set[int] | None = None
        self._unsubscribe = packets.subscribe_raw(self._on_packet)
        subscribe_reader_end = getattr(packets, "subscribe_reader_end", None)
        self._unsubscribe_reader_end = (
            None if subscribe_reader_end is None else subscribe_reader_end(self._end_requests)
        )

    def _record_damage_descriptor(self, slot, item, *, received):
        if received and item is not None:
            self._damage_descriptors[slot] = item
            return
        observed = self._damage_descriptors.get(slot)
        # A verdict can corroborate an existing packet for this slot, but a
        # reconstructed descriptor cannot establish fresh item data.
        if item is None or (observed is not None and _stack_snapshot(item) != _stack_snapshot(observed)):
            self._damage_descriptors.pop(slot, None)

    def _set_armor_slot(self, slot, item, *, received=False):
        if item is None:
            self._armor_slots.pop(slot, None)
        else:
            self._armor_slots[slot] = item
        if 0 <= slot < len(_DAMAGE_ARMOR_SLOTS):
            if self._verdict_equipment_slots is not None:
                self._verdict_equipment_slots.add(slot)
            endpoint = _DAMAGE_ARMOR_SLOTS[slot]
            if received:
                self._observe_armor_slot(endpoint, item)
            else:
                self._record_damage_descriptor(endpoint, item, received=False)

    def _observe_armor_slot(self, endpoint, item):
        self._record_damage_descriptor(endpoint, item, received=True)
        index = endpoint[1]
        if self._cursor_window is not None and _valid_transfer_stack(item):
            self._window_armor_slots[index] = (_stack_snapshot(item), self._game_mode_generation())
        else:
            self._window_armor_slots.pop(index, None)
        self._observe_transfer_slot(endpoint, item)

    def _set_offhand_slot(self, item, *, received=False):
        self._offhand_slot = item
        if self._verdict_equipment_slots is not None:
            self._verdict_equipment_slots.add(_OFFHAND_EQUIPMENT_INDEX)
        self._record_damage_descriptor(_DAMAGE_OFFHAND_SLOT, item, received=received)
        if received:
            self._observe_transfer_slot(_DAMAGE_OFFHAND_SLOT, item)

    def _set_slot(self, slot, item, *, drop_origin=None, received=False):
        slot = int(slot)
        if self._verdict_before is not None:
            self._record_slot_before(slot, self._verdict_before)
        self._drop_key_counts.pop(slot, None)
        if drop_origin is None:
            self._drop_origins.pop(slot, None)
        else:
            self._drop_origins[slot] = drop_origin
        if 0 <= slot < 9:
            # A reconstructed verdict must not erase a newer observation
            # that already disagreed with the previous inventory descriptor.
            if received or self._main_slot_agrees_with_equipment(slot, self._observed_stack(slot)):
                self._record_damage_descriptor((None, slot), item, received=received)
        if item is None:
            self._slots.pop(slot, None)
        else:
            self._slots[slot] = item
        if received:
            self._count_observation_gaps.discard(slot)
        event = self._events.get(slot)
        if event is not None:
            event.set()
        self._changed.set()

    def _set_cursor_window(self, window: object | None) -> None:
        if window is not self._cursor_window and self._personal_inventory_refresh is not None:
            refresh = self._personal_inventory_refresh
            self._personal_inventory_refresh = None
            if not refresh.done():
                error = (ConnectionError("connection ended during personal inventory refresh")
                         if self._request_stream_ended else RuntimeError("personal inventory window changed during refresh"))
                self._fail_request(refresh, error)
        self._cursor_window = window
        self._cursor_item = None
        self._window_armor_slots.clear()

    async def _refresh_personal_inventory(self, window, *, timeout: float, grid_slots=(), read_grid_slot=None) -> None:
        if not isfinite(timeout) or timeout < 0:
            raise ValueError("timeout must be finite and nonnegative")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        def check_window():
            if self._request_stream_ended:
                raise ConnectionError("connection ended during personal inventory refresh")
            if self._cursor_window is not window:
                raise RuntimeError("personal inventory window changed during refresh")

        check_window()
        if self._personal_inventory_refresh is not None:
            raise RuntimeError("personal inventory refresh already in progress")

        b = self.packets.protocol.binding
        request = b.InventoryTransactionPacket(
            legacy_request_id=b.ItemStackLegacyRequestId(raw_id=0),
            variant_transaction=b.InventoryMismatchData(transaction=b.InventoryTransaction(actions=[])),
        )
        updated = loop.create_future()
        self._personal_inventory_refresh = updated
        submitted = sent = main_complete = ui_complete = False
        ui_slots = (0, *grid_slots)

        def wake_if_observed():
            if sent and main_complete and ui_complete and not updated.done():
                updated.set_result(None)

        def observe(raw):
            nonlocal main_complete, ui_complete
            if not submitted or self._cursor_window is not window:
                return
            if raw.packet_id == b.InventoryContentPacket.ID:
                packet = self.packets.protocol.decode(raw)
                inventory_id = int(packet.inventory_id)
                slots = packet.slots
                if inventory_id == int(b.ContainerID.INVENTORY):
                    main_complete = len(slots) == _MAIN_INVENTORY_SIZE and all(map(_valid_transfer_stack, slots))
                elif inventory_id == int(b.ContainerID.PLAYER_ONLY_UI):
                    ui_complete = len(slots) > ui_slots[-1] and all(_valid_transfer_stack(slots[slot]) for slot in ui_slots)
                else:
                    return
            elif raw.packet_id not in (b.InventorySlotPacket.ID, b.InventoryTransactionPacket.ID,
                                       b.ItemStackResponsePacket.ID):
                return
            wake_if_observed()

        def before_send():
            nonlocal submitted
            check_window()
            if updated.cancelled():
                raise asyncio.CancelledError
            if loop.time() >= deadline:
                raise TimeoutError
            submitted = True

        async def send():
            nonlocal sent
            try:
                await self.packets.send(request, _before_send=before_send)
            except Exception as error:
                if not updated.done():
                    self._fail_request(updated, error)
            else:
                sent = True
                wake_if_observed()

        unsubscribe = self.packets.subscribe_raw(observe)
        sending = asyncio.create_task(send())
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    await updated
                    check_window()
                    if loop.time() >= deadline:
                        raise TimeoutError
                    # A later packet can supersede a report before this waiter resumes.
                    if (main_complete and ui_complete and _valid_transfer_stack(self._cursor_item)
                            and all(self._known_main_transfer_slot(slot) is not None for slot in range(_MAIN_INVENTORY_SIZE))
                            and all(_valid_transfer_stack(read_grid_slot(slot)) for slot in grid_slots)):
                        return
                    updated = self._personal_inventory_refresh = loop.create_future()
        finally:
            unsubscribe()
            if self._personal_inventory_refresh is updated:
                self._personal_inventory_refresh = None
            if not sending.done():
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)

    def _observe_cursor_item(self, source: Literal["inventory_content", "inventory_slot"], item) -> None:
        if self._cursor_window is not None:
            self._cursor_item = item if _valid_transfer_stack(item) else None
            self._observe_transfer_slot((id(self._cursor_window), 0), self._cursor_item)
        if self._request_stream_ended or item is None:
            return
        count = int(item.stack_size)
        if int(item.id) == 0:
            if count == 0:
                self._last_cursor_observation = CursorObservation(source, 0, None, None)
        elif count > 0:
            observed = _stack_snapshot(item)
            self._last_cursor_observation = CursorObservation(source, count, observed.net_id, observed)

    def _observe_cursor_response(self, response, binding) -> None:
        if self._request_stream_ended or getattr(response, "result", None) != binding.ItemStackNetResult.SUCCESS:
            return
        for container in response.containers or ():
            if container.full_container_name.name != binding.ContainerEnumName.CURSOR_CONTAINER:
                continue
            for slot in container.slots:
                if int(slot.slot) == 0:
                    net_id = slot.item_stack_net_id
                    self._last_cursor_observation = CursorObservation(
                        "item_stack_response", int(slot.amount), None if net_id is None else int(net_id.raw_id), None,
                    )

    def _on_packet(self, raw):
        b = self.packets.protocol.binding
        if raw.packet_id == b.ItemStackResponsePacket.ID:
            try:
                responses = self.packets.protocol.decode(raw).responses
            except Exception as error:
                # Without decoded IDs any pending verdict may belong to this packet.
                self._fail_pending_requests(
                    ValueError, "could not decode item-stack response", error, retain_submitted_ownership=True,
                )
                return
            for response in responses:
                self._observe_cursor_response(response, b)
                request_id = int(response.client_request_id.raw_id)
                pending = self._pending_requests.get(request_id)
                if pending is None or (pending.checked_at_write and not pending.submitted):
                    continue
                reply = pending.reply
                answered = reply.done()
                if answered and not pending.has_failed_submission():
                    self._retire_stack_request(request_id)
                    if pending.exclusive_exchange and response.result.name == "SUCCESS":
                        pending.on_unconfirmed()
                    continue
                try:
                    if pending.exclusive_exchange and any(
                        other is not response and int(other.client_request_id.raw_id) == request_id
                        for other in responses
                    ):
                        raise ValueError("duplicate verdict for an item-stack exchange request")
                    if not answered:
                        self._mark_range_overlap({
                            (None, int(slot.slot))
                            for container in response.containers or ()
                            if container.full_container_name.name.name in _PLAYER_CONTAINERS
                            for slot in container.slots
                        }, except_request=pending)
                    # A failed wait still needs the same slot checks on a matching verdict.
                    before, equipment_slots = self._apply_inventory_verdict(pending, response)
                except Exception as error:
                    if not answered:
                        self._fail_stack_request(pending, error)
                else:
                    if not answered:
                        reply.set_result(response)
                    # Apply all slot corrections for this verdict before exposing its change.
                    equipment = self._equipment_changes(equipment_slots, received=False)
                    self._notify_held_item()
                    self._notify_inventory_changes(before)
                    self._notify_equipment_changes(*equipment)
                finally:
                    self._retire_stack_request(request_id)
        elif raw.packet_id == b.DisconnectPacket.ID:
            self._end_requests()
        elif raw.packet_id == b.InventoryContentPacket.ID:
            packet = self.packets.protocol.decode(raw)
            inventory_id = int(packet.inventory_id)
            if inventory_id == int(b.ContainerID.PLAYER_ONLY_UI):
                slots = packet.slots
                self._observe_cursor_item("inventory_content", slots[0] if slots else None)
                return
            if inventory_id == int(b.ContainerID.ARMOR):
                self._armor_slots = dict(enumerate(packet.slots))
                for endpoint in _DAMAGE_ARMOR_SLOTS:
                    self._observe_armor_slot(endpoint, self._armor_slots.get(endpoint[1]))
                self._notify_equipment_changes(*self._equipment_changes(range(len(_ARMOR_SLOT_NAMES))))
                return
            if inventory_id == int(b.ContainerID.OFFHAND):
                self._set_offhand_slot(packet.slots[0] if packet.slots else None, received=True)
                self._notify_equipment_changes(*self._equipment_changes((_OFFHAND_EQUIPMENT_INDEX,)))
                return
            if inventory_id != int(b.ContainerID.INVENTORY):
                return
            previous = self._slots
            before = previous if self._slot_observers else None
            self._slots = dict(enumerate(packet.slots))
            for slot in range(9):
                self._record_damage_descriptor((None, slot), self._slots.get(slot), received=True)
            self._unconfirmed_transfer_slots.difference_update(self._slots)
            if len(self._slots) == _MAIN_INVENTORY_SIZE:
                for request_id, pending in tuple(self._pending_requests.items()):
                    superseded = pending.superseded_by_main_inventory
                    if superseded is not None and pending.has_failed_submission() and superseded():
                        self._retire_stack_request(request_id)
            self._observe_transfer_content(None, previous, self._slots)
            self._drop_origins.clear()
            self._drop_key_counts.clear()
            self._count_observation_gaps.clear()
            for event in self._events.values():
                event.set()
            self._changed.set()
            self._notify_held_item()
            self._notify_inventory_changes(before, complete=True)
        elif raw.packet_id == b.InventorySlotPacket.ID:
            packet = self.packets.protocol.decode(raw)
            inventory_id = int(packet.inventory_id)
            if inventory_id == int(b.ContainerID.PLAYER_ONLY_UI) and int(packet.slot) == 0:
                self._observe_cursor_item("inventory_slot", packet.item)
            elif inventory_id == int(b.ContainerID.INVENTORY):
                slot = int(packet.slot)
                before = {slot: self._slots.get(slot)} if self._observes_inventory_slot(slot) else None
                self._unconfirmed_transfer_slots.discard(slot)
                try:
                    self._set_slot(slot, packet.item, received=True)
                except Exception:
                    self._count_observation_gaps.add(slot)
                    self._changed.set()
                    raise
                self._observe_transfer_slot((None, slot), packet.item)
                if slot == self._selected_slot:
                    self._notify_held_item()
                self._notify_inventory_changes(before)
            elif inventory_id == int(b.ContainerID.ARMOR):
                slot = int(packet.slot)
                self._set_armor_slot(slot, packet.item, received=True)
                if 0 <= slot < len(_ARMOR_SLOT_NAMES):
                    self._notify_equipment_changes(*self._equipment_changes((slot,)))
            elif inventory_id == int(b.ContainerID.OFFHAND) and int(packet.slot) == 0:
                self._set_offhand_slot(packet.item, received=True)
                self._notify_equipment_changes(*self._equipment_changes((_OFFHAND_EQUIPMENT_INDEX,)))
        elif raw.packet_id == b.MobEquipmentPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if packet.runtime_id == self.player_id and int(packet.container_id) == int(b.ContainerID.INVENTORY):
                selected = int(packet.selected_slot)
                if 0 <= selected < 9:
                    item = packet.item if int(packet.slot) == selected else None
                    self._record_damage_descriptor((None, selected), item, received=True)
                    self._observe_selection(selected, equipment=_stack_snapshot(item))
        elif raw.packet_id == b.PlayerHotbarPacket.ID:
            packet = self.packets.protocol.decode(raw)
            if packet.should_select_slot and int(packet.container_id) == int(b.ContainerID.INVENTORY):
                self._observe_selection(int(packet.selected_slot))
        elif raw.packet_id == b.InventoryTransactionPacket.ID:
            packet = self.packets.protocol.decode(raw)
            before = {} if self._slot_observers else None
            equipment_slots = set()
            # Apply server-initiated container slot changes, including automatic pickup.
            transaction = getattr(packet.variant_transaction, "transaction", None)
            for action in getattr(transaction, "actions", ()):
                source = action.source
                if source.type.name != "CONTAINER_INVENTORY" or source.container_id is None:
                    continue
                inventory_id = int(source.container_id)
                if inventory_id == int(b.ContainerID.INVENTORY):
                    slot = int(action.slot)
                    self._record_slot_before(slot, before)
                    self._unconfirmed_transfer_slots.discard(slot)
                    self._set_slot(slot, action.to_item_descriptor, received=True)
                    self._observe_transfer_slot((None, slot), action.to_item_descriptor)
                elif inventory_id == int(b.ContainerID.ARMOR):
                    slot = int(action.slot)
                    self._set_armor_slot(slot, action.to_item_descriptor, received=True)
                    if 0 <= slot < len(_ARMOR_SLOT_NAMES):
                        equipment_slots.add(slot)
                elif inventory_id == int(b.ContainerID.OFFHAND) and int(action.slot) == 0:
                    self._set_offhand_slot(action.to_item_descriptor, received=True)
                    equipment_slots.add(_OFFHAND_EQUIPMENT_INDEX)
            equipment = self._equipment_changes(equipment_slots)
            self._notify_held_item()
            self._notify_inventory_changes(before)
            self._notify_equipment_changes(*equipment)

    def subscribe_equipment_slot_changes(
        self, callback: Callable[[EquipmentSlotChange], None], *, slot: _EquipmentSlot | None = None,
    ) -> Callable[[], None]:
        from .compression import PacketConnection

        if self._request_stream_ended:
            raise ConnectionError("inventory observation ended")
        if slot is not None and (not isinstance(slot, str) or slot not in _EQUIPMENT_SLOT_NAMES):
            raise ValueError("equipment slot must be head, chest, legs, feet or offhand")
        return PacketConnection._subscribe(self._equipment_observers, _EquipmentSlotObserver(slot, callback))

    def _equipment_changes(self, slots, *, received=True):
        if self._request_stream_ended:
            return [], ()
        changes = []
        for slot in sorted(slots):
            item = self._offhand_slot if slot == _OFFHAND_EQUIPMENT_INDEX else self._armor_slots.get(slot)
            # A verdict can invalidate a description without supplying a replacement.
            if not received and (item is None or (not item.id and item.stack_size)):
                continue
            before = self._equipment_observations.get(slot)
            after = _stack_snapshot(item)
            if before == after:
                continue
            if after is None:
                self._equipment_observations.pop(slot, None)
            else:
                self._equipment_observations[slot] = after
            if self._equipment_observers:
                changes.append(EquipmentSlotChange(_EQUIPMENT_SLOT_NAMES[slot], before, after))
        return changes, tuple(self._equipment_observers) if changes else ()

    def _notify_equipment_changes(self, changes, observers) -> None:
        for change in changes:
            for observer in observers:
                if (observer.slot is not None and observer.slot != change.slot) or observer not in self._equipment_observers:
                    continue
                try:
                    observer.callback(change)
                except (Exception, asyncio.CancelledError) as error:
                    asyncio.get_running_loop().call_exception_handler({
                        "message": "equipment observer failed", "exception": error, "callback": observer.callback,
                    })

    def subscribe_inventory_changes(
        self, callback: Callable[[InventorySlotChange], None], *, slot: int | None = None,
    ) -> Callable[[], None]:
        """Subscribe to server-observed main inventory changes and return an unsubscribe function."""
        from .compression import PacketConnection

        if self._request_stream_ended:
            raise ConnectionError("inventory observation ended")
        if slot is not None and (type(slot) is not int or not 0 <= slot < _MAIN_INVENTORY_SIZE):
            raise ValueError("inventory slot must be in 0..35")

        return PacketConnection._subscribe(self._slot_observers, _InventorySlotObserver(slot, callback))

    def _observes_inventory_slot(self, slot: int) -> bool:
        return bool(self._slot_observers) and 0 <= slot < _MAIN_INVENTORY_SIZE and any(
            observer.slot is None or observer.slot == slot for observer in self._slot_observers
        )

    def _record_slot_before(self, slot: int, before) -> None:
        if before is not None and slot not in before and self._observes_inventory_slot(slot):
            before[slot] = self._slots.get(slot)

    def _apply_inventory_verdict(self, pending, response):
        before = self._verdict_before = {} if self._slot_observers else None
        equipment_slots = self._verdict_equipment_slots = set()
        try:
            pending.apply(response)
        finally:
            self._verdict_before = None
            self._verdict_equipment_slots = None
        return before, equipment_slots

    def _notify_inventory_changes(self, before, *, complete=False) -> None:
        if before is None or not self._slot_observers or (not complete and not before):
            return
        observers = tuple(self._slot_observers)
        if complete:
            selected = {observer.slot for observer in observers}
            slots = range(_MAIN_INVENTORY_SIZE) if None in selected else sorted(selected)
        else:
            slots = sorted(before)
        changes = []
        for slot in slots:
            previous, current = before.get(slot), self._slots.get(slot)
            if previous is current:
                continue
            old, new = _stack_snapshot(previous), _stack_snapshot(current)
            if old != new:
                changes.append(InventorySlotChange(slot, old, new))
        for change in changes:
            for observer in observers:
                if (observer.slot is not None and observer.slot != change.slot) or observer not in self._slot_observers:
                    continue
                try:
                    observer.callback(change)
                except (Exception, asyncio.CancelledError) as error:
                    asyncio.get_running_loop().call_exception_handler({
                        "message": "inventory observer failed", "exception": error, "callback": observer.callback,
                    })

    @property
    def slots(self) -> dict[int, object]:
        """Latest server-described inventory slots; missing slots are unknown."""
        return dict(self._slots)

    def client_slots(self) -> dict[int, object]:
        """Inventory as presented by the player, including submitted drop keys."""
        slots = self.slots
        for slot in self._drop_key_counts:
            slots[slot] = self.item_or_empty(slot)
        return slots

    @property
    def armor_slots(self) -> dict[int, object]:
        """Latest server-described armor slots; missing slots are not observations."""
        return dict(self._armor_slots)

    @property
    def offhand_item(self):
        """Latest server-described offhand item, or None when not observed."""
        return self._offhand_slot

    @property
    def held_item(self) -> HeldItemSnapshot:
        """Return an independent snapshot of the selected main-hand slot."""
        slot = self._selected_slot
        return HeldItemSnapshot(slot, self._selection_source, self._observed_stack(slot), self._drop_key_counts.get(slot))

    def _observed_stack(self, slot: int) -> HeldItemStack | None:
        return _stack_snapshot(self._slots.get(slot))

    def _main_slot_agrees_with_equipment(
        self, slot: int, expected: HeldItemStack | None, *, correction: HeldItemStack | None = None,
    ) -> bool:
        """Accept absent corroboration or an exact match to either allowed snapshot."""
        equipped = self._damage_descriptors.get((None, slot))
        if equipped is None:
            return True
        observed = _stack_snapshot(equipped)
        return observed == expected or observed == correction

    def _has_confirmed_selection(self, slot: int, item) -> bool:
        expected = _stack_snapshot(item)
        return (expected is not None and bool(expected.item_id) == (expected.count > 0)
                and (expected.item_id == 0 or len(expected.user_data_buffer) >= 10)
                and not self._request_stream_ended and not self._selection_writes
                and slot == self._selected_slot and self._selected_equipment == self._observed_stack(slot) == expected
                and not self._main_transfer_slot_is_unconfirmed(slot) and slot not in self._drop_key_counts
                and not self._requests_for_endpoints(((None, slot),)))

    def _observed_damage_equipment(self) -> tuple[tuple[HeldItemStack, ...], tuple[HeldItemStack, ...]] | None:
        """Read complete armor and possible hand stacks for an equipment-dependent estimate."""
        if self._request_stream_ended or self._swap_slots_need_observation((*_DAMAGE_ARMOR_SLOTS, _DAMAGE_OFFHAND_SLOT)):
            return None
        hotbar = (self._selected_slot,) if self._selection_source == "server" else tuple(range(9))
        if any(self._main_transfer_slot_is_unconfirmed(slot) or slot in self._drop_key_counts for slot in hotbar):
            return None
        armor = tuple(_stack_snapshot(self._damage_descriptors.get(slot)) for slot in _DAMAGE_ARMOR_SLOTS)
        hands = (_stack_snapshot(self._damage_descriptors.get(_DAMAGE_OFFHAND_SLOT)),
                 *(_stack_snapshot(self._damage_descriptors.get((None, slot))) for slot in hotbar))
        for stack in (*armor, *hands):
            if stack is None or bool(stack.item_id) != (stack.count > 0):
                return None
            # A verdict can preserve a stack's type and assign an ID while
            # omitting its item data. A vanilla no-NBT descriptor has a buffer.
            if stack.item_id and len(stack.user_data_buffer) < 10:
                return None
        return armor, hands

    async def wait_for_held_item_change(self, *, timeout: float | None = 15) -> HeldItemSnapshot:
        """Return the first changed main-hand snapshot observed after starting the wait."""
        if self._request_stream_ended:
            raise ConnectionError("connection ended before a held-item change")
        waiter = asyncio.get_running_loop().create_future()
        self._held_item_waiters[waiter] = self.held_item
        try:
            async with asyncio.timeout(timeout):
                return await waiter
        finally:
            self._held_item_waiters.pop(waiter, None)

    def _notify_held_item(self) -> None:
        if not self._held_item_waiters:
            return
        current = self.held_item
        for waiter, baseline in tuple(self._held_item_waiters.items()):
            if not waiter.done() and current != baseline:
                self._held_item_waiters.pop(waiter)
                waiter.set_result(current)

    def _allocate_request_id(self) -> int:
        # One request ID space for armor and open-container operations.
        request_id = self._next_request_id
        self._next_request_id -= 2
        return request_id

    @staticmethod
    def _fail_request(reply, error):
        reply.set_exception(error)
        # The caller may have stopped waiting. Its next read can still raise this error.
        reply.exception()

    def _fail_stack_request(self, pending, error):
        if pending.submitted:
            if pending.on_failed_submission is not None:
                pending.on_failed_submission()
            elif pending.exclusive_exchange:
                pending.on_unconfirmed()
        self._fail_request(pending.reply, error)

    def _retire_stack_request(self, request_id: int) -> _PendingStackRequest | None:
        pending = self._pending_requests.pop(request_id, None)
        if pending is not None and pending.on_retired is not None:
            pending.on_retired()
        return pending

    def _fail_pending_requests(self, error_type, message, cause, *, retain_submitted_ownership=False):
        for request_id, pending in tuple(self._pending_requests.items()):
            if not pending.reply.done():
                error = error_type(message)
                error.__cause__ = cause
                self._fail_stack_request(pending, error)
            if not (retain_submitted_ownership and pending.retain_uncertain_submission()):
                self._retire_stack_request(request_id)

    def _end_requests(self, cause=None):
        self._request_stream_ended = True
        self._last_cursor_observation = None
        self._set_cursor_window(None)
        self._slot_observers.clear()
        self._equipment_observers.clear()
        self._equipment_observations.clear()
        self._fail_pending_requests(ConnectionError, "connection ended before an item-stack verdict", cause)
        for waiter in self._held_item_waiters:
            if not waiter.done():
                error = ConnectionError("connection ended before a held-item change")
                error.__cause__ = cause
                self._fail_request(waiter, error)
        self._held_item_waiters.clear()
        self._unconfirmed_transfer_slots.clear()
        self._unconfirmed_swap_slots.clear()
        for task in tuple(self._request_sends):
            task.cancel()

    def _requests_for_endpoints(self, endpoints, *, allow_possible=True):
        return tuple(pending for pending in self._pending_requests.values() if any(
            _transfer_endpoints_match(owned, requested, allow_possible=allow_possible)
            for owned in pending.endpoints for requested in endpoints
        ))

    def _has_submitted_request(self, endpoints, *, except_request=None, exclusive_only=False):
        return any(other is not except_request and other.submitted and (not exclusive_only or other.exclusive_exchange)
                   for other in self._requests_for_endpoints(endpoints))

    def _swap_slots_need_observation(self, endpoints):
        return any(_transfer_endpoints_match(old, endpoint, allow_possible=True)
                   for old in self._unconfirmed_swap_slots for endpoint in endpoints)

    def _main_transfer_slot_is_unconfirmed(self, index: int) -> bool:
        return index in self._unconfirmed_transfer_slots or self._swap_slots_need_observation(((None, index),))

    def _can_plan_main_slot_write(self, index: int, *, exclusive_only: bool = True) -> bool:
        return (not self._main_transfer_slot_is_unconfirmed(index)
                and not self._has_submitted_request(((None, index),), exclusive_only=exclusive_only))

    def _mark_range_overlap(self, endpoints, *, except_request):
        for pending in self._requests_for_endpoints(endpoints, allow_possible=False):
            if pending is not except_request and pending.on_unconfirmed is not None:
                pending.on_unconfirmed()

    def _observe_transfer_content(self, container, previous, current) -> None:
        if self._pending_requests or self._unconfirmed_swap_slots:
            for index, item in current.items():
                self._observe_transfer_slot((container, index), item)
            # A content packet replaces the previous observation, including omitted slots.
            for index in previous.keys() - current.keys():
                self._observe_transfer_slot((container, index), None)

    def _observe_transfer_slot(self, endpoint: _TransferEndpoint, item: object | None) -> None:
        if self._unconfirmed_swap_slots and _valid_transfer_stack(item):
            self._unconfirmed_swap_slots = {
                old for old in self._unconfirmed_swap_slots if not _transfer_endpoints_match(old, endpoint)
            }
        for pending in self._pending_requests.values():
            if pending.submitted and pending.on_slot_observed is not None:
                for owned in pending.endpoints:
                    if _transfer_endpoints_match(owned, endpoint):
                        pending.on_slot_observed(owned, item)

    @staticmethod
    def _request_player_endpoints(request):
        endpoints = set()
        for action in request.actions:
            for part in (getattr(action, "source", None), getattr(action, "destination", None)):
                container = getattr(part, "full_container_name", None)
                if container is None:
                    continue
                if container.name.name in _PLAYER_CONTAINERS:
                    endpoints.add((None, int(part.slot)))
                elif container.name.name == "ARMOR_CONTAINER":
                    endpoints.add(("ARMOR_CONTAINER", int(part.slot)))
                elif container.name.name == _OFFHAND_CONTAINER:
                    endpoints.add(_DAMAGE_OFFHAND_SLOT)
        return frozenset(endpoints)

    async def _request_item_stack(self, request, apply, *, timeout, queued=False, before_send=None,
                                  after_send=None, _endpoints=None, _range_step=False,
                                  _wait_for=(), _on_unconfirmed=None, _on_slot_observed=None,
                                  _at_write=None, _automatic_unequip=False, _exact_offhand_take=False,
                                  _exclusive_exchange=False, _creative_armor=False, _on_failed_submission=None):
        """Own pending replies for inventory, containers, trading, recipes, enchanting and creative actions.

        The operation owns its slot/window checks and supplies synchronous hooks.
        `before_send` may prepare or reject the request before encoding; `_at_write`
        may reject it after encoding, before transport. `after_send` reports a local
        send, not a verdict. `_on_slot_observed` runs for each matching endpoint
        when a slot is observed while its submitted request is pending.
        `_on_unconfirmed` runs for other pending requests with definite endpoint
        overlap on submission or before applying a reply reporting overlapping
        player inventory slots. These three hooks must return without raising.
        `apply` runs inline on the reader before resolving the matching reply.
        An ordinary exception fails the reply without rolling back applied changes.

        Caller timeout or cancellation withdraws only an unsubmitted deferred or
        write-checked request. Other requests may still send or apply a late
        verdict. After a send or decode error, a request with an
        _on_failed_submission hook keeps its endpoints and checks its matching
        late verdict without reopening the caller's reply.
        Disconnect or reader end fails pending replies and cancels sends.
        A creative armor request cannot overlap a submitted request for the same armor slot.
        """
        if self._request_stream_ended:
            raise ConnectionError("item-stack request stream is closed")
        request_id = int(request.client_request_id.raw_id)
        endpoints = self._request_player_endpoints(request) if _endpoints is None else _endpoints
        armor_endpoints = endpoints.intersection(_DAMAGE_ARMOR_SLOTS)

        def require_confirmed_endpoints():
            if self._swap_slots_need_observation(endpoints):
                reason = "unconfirmed" if _range_step else "unconfirmed item-stack slot needs a fresh server observation"
                raise _InventoryMoveNotSubmitted(reason)

        # A request prepared from a stale descriptor stays stale even if an
        # observation arrives before the send task runs. Deferred transfers
        # build their request after the pending exchange has settled.
        if not _wait_for:
            require_confirmed_endpoints()
        reply = asyncio.get_running_loop().create_future()
        pending = _PendingStackRequest(
            reply, apply, endpoints, _range_step, _on_unconfirmed, _on_slot_observed,
            checked_at_write=_at_write is not None, automatic_unequip=_automatic_unequip,
            exact_offhand_take=_exact_offhand_take, exclusive_exchange=_exclusive_exchange,
            creative_armor=_creative_armor, on_failed_submission=_on_failed_submission,
        )

        def submit():
            if armor_endpoints and any(other is not pending and other.submitted
                                       and (pending.creative_armor or other.creative_armor)
                                       for other in self._requests_for_endpoints(armor_endpoints)):
                raise RuntimeError("the armor slot has an item-stack request in flight")
            if self._has_submitted_request(endpoints, except_request=pending, exclusive_only=True):
                raise _InventoryMoveNotSubmitted("unconfirmed")
            require_confirmed_endpoints()
            if _at_write is not None:
                if reply.done():
                    raise RuntimeError("item-stack request ended before submission")
                _at_write()
            if armor_endpoints and not _range_step:
                # Other armor operations can accept receipts without describing the armor endpoint.
                for _, index in armor_endpoints:
                    self._window_armor_slots.pop(index, None)
            self._mark_range_overlap(endpoints, except_request=pending)
            pending.submitted = True

        async def send():
            b = self.packets.protocol.binding
            try:
                if _wait_for:
                    await asyncio.wait(_wait_for)
                if reply.done():
                    return
                if before_send is not None:
                    before_send()
                packet = b.ItemStackRequestPacket(requests=[request])
                if _at_write is None:
                    submit()
                    await self.packets.send(packet)
                else:
                    await self.packets.send(packet, _before_send=submit)
                if after_send is not None:
                    after_send()
            except Exception as error:
                if self._pending_requests.get(request_id) is pending:
                    if not pending.retain_uncertain_submission():
                        self._retire_stack_request(request_id)
                    if not reply.done():
                        self._fail_stack_request(pending, error)

        task = None
        try:
            # asyncio may reject a delay when entering the timeout. Publish
            # the request and start its send only after that succeeds.
            async with (nullcontext() if queued else asyncio.timeout(timeout)):
                self._pending_requests[request_id] = pending
                if queued:
                    self._qa_requests[request_id] = reply
                task = asyncio.create_task(send())
                self._request_sends.add(task)
                task.add_done_callback(self._request_sends.discard)
                if queued:
                    return request_id
                return await asyncio.shield(reply)
        except (TimeoutError, asyncio.CancelledError) as error:
            if task is None:
                raise
            if (_wait_for or _at_write is not None) and not pending.submitted and self._retire_stack_request(request_id) is pending:
                task.cancel()
                reply.cancel()
            if _range_step:
                if reply.done() and not reply.cancelled() and reply.exception() is None:
                    # The matching verdict has already finished applying in the packet reader.
                    error._item_stack_response = reply.result()
                elif pending.submitted or not reply.done():
                    # A write may have started or still be queued.
                    error._item_stack_request_id = request_id
            raise
        except ConnectionError as error:
            if _range_step and pending.submitted:
                error._item_stack_request_id = request_id
            raise

    def _qa_response(self, request_id: int):
        reply = self._qa_requests.get(request_id)
        return reply.result() if reply is not None and reply.done() else None

    def _main_inventory_has_count_gaps(self) -> bool:
        return any(0 <= slot < _MAIN_INVENTORY_SIZE for slot in self._count_observation_gaps)

    def count_item(self, item_id: int) -> int:
        """Sum the latest server-described inventory slots for a numeric item ID."""
        return sum(
            int(item.stack_size) for item in self._slots.values()
            if int(item.id) == item_id
        )

    async def wait_for_item_count(self, item_id: int, minimum: int, *, timeout: float = 15) -> int:
        """Wait for an observed inventory count; unrelated slot changes are allowed."""
        async with asyncio.timeout(timeout):
            while True:
                if self._count_observation_gaps:
                    raise RuntimeError("inventory count is not current after a failed slot update")
                count = self.count_item(item_id)
                if count >= minimum:
                    return count
                self._changed.clear()
                await self._changed.wait()

    @property
    def selected_slot(self) -> int:
        """Hotbar slot for subsequent inputs, updated by server corrections."""
        return self._selected_slot

    @property
    def selection_revision(self) -> int:
        """Advance whenever the local selection changes, including a round trip."""
        return self._selection_revision

    def _apply_selection(
        self, slot: int, order: int, source: Literal["local", "server"], *, equipment: HeldItemStack | None = None,
    ) -> None:
        if order <= self._applied_selection_order:
            return
        self._applied_selection_order = order
        if equipment is not None or slot != self._selected_slot:
            self._selected_equipment = equipment
        if slot != self._selected_slot:
            self._selected_slot = slot
            self._selection_revision += 1
            self._selection_source = source
        elif source == "server" or self._selection_source == "default":
            self._selection_source = source
        self._notify_held_item()

    def _observe_selection(self, slot: int, *, equipment: HeldItemStack | None = None) -> None:
        if 0 <= slot < 9:
            self._apply_selection(slot, next(self._selection_order), "server", equipment=equipment)

    async def _send_selection(
        self, packet, slot: int, *, equipment: HeldItemStack | None = None,
        _before_send: Callable[[], None] | None = None,
    ) -> None:
        # Reserve order before handing the packet to the transport. Only
        # successful sends and received corrections can advance the selection.
        order = next(self._selection_order)
        self._selection_writes += 1
        try:
            if _before_send is None:
                await self.packets.send(packet)
            else:
                await self.packets.send(packet, _before_send=_before_send)
            self._apply_selection(slot, order, "local", equipment=equipment)
        finally:
            self._selection_writes -= 1

    def item_or_empty(self, slot: int):
        """Return the client's item for input, using the last known stack identity.

        A submitted drop key predicts the count until the server describes that
        slot again. Unseen slots use the client's initial empty-hand descriptor.
        """
        item = self._slots.get(slot)
        if slot in self._drop_key_counts:
            return self._stack_at_count(item, self._drop_key_counts[slot])
        return item if item is not None else self._stack_at_count(None, 0)

    def _stack_at_count(self, item, count: int):
        b = self.packets.protocol.binding
        if count == 0:
            return b.SerializedNetworkItemStackDescriptor(
                id=0, stack_size=0, aux_value=0, net_id_variant=None,
                block_runtime_id=0, user_data_buffer=b"",
            )
        return b.SerializedNetworkItemStackDescriptor(
            id=item.id, stack_size=count, aux_value=item.aux_value, net_id_variant=item.net_id_variant,
            block_runtime_id=item.block_runtime_id, user_data_buffer=item.user_data_buffer,
        )

    async def wait_for_item(self, slot: int, timeout: float = 15):
        """Return the current server-reported nonempty inventory slot."""
        event = self._events.setdefault(slot, asyncio.Event())
        async with asyncio.timeout(timeout):
            while True:
                item = self._slots.get(slot)
                if item is not None and int(item.id) != 0:
                    return item
                event.clear()
                await event.wait()

    async def select_hotbar(self, slot: int) -> None:
        """Request a selected hotbar slot; only BDS can confirm the held item."""
        if not 0 <= slot < 9:
            raise ValueError("hotbar slot must be between 0 and 8")
        if _supports_feature(self.packets.protocol.number, "ordinary_survival_actions"):
            await self.announce_equipment(slot, self.item_or_empty(slot))
            return
        b = self.packets.protocol.binding
        # BDS 1.26.52 accepted PlayerHotbar when MobEquipment alone did not switch the slot.
        await self._send_selection(b.PlayerHotbarPacket(
            selected_slot=slot,
            container_id=b.ContainerID.INVENTORY,
            should_select_slot=True,
        ), slot)

    async def announce_equipment(self, slot: int, item, *, _before_send: Callable[[], None] | None = None) -> None:
        """Carry the server-observed item descriptor for a use transaction."""
        b = self.packets.protocol.binding
        await self._send_selection(b.MobEquipmentPacket(
            runtime_id=self.player_id,
            item=item,
            slot=slot,
            selected_slot=slot,
            container_id=b.ContainerID.INVENTORY,
        ), slot, equipment=_stack_snapshot(item), _before_send=_before_send)



    def _require_no_automatic_unequip(self, armor_slot: int, inventory_slot: int) -> None:
        endpoints = (("ARMOR_CONTAINER", armor_slot), (None, inventory_slot))
        if any(pending.automatic_unequip for pending in self._requests_for_endpoints(endpoints)):
            raise RuntimeError("an armor transfer slot has an automatic unequip request in flight")

    def _watch_ordinary_armor_slot(self, armor_slot, armor_before, main_slot, main_after):
        window = self._cursor_window
        mode = self._game_mode_generation()
        endpoint = _DAMAGE_ARMOR_SLOTS[armor_slot]
        original = _stack_snapshot(armor_before)

        def same_window_scope():
            return self._cursor_window is window and self._game_mode_generation() is mode

        def keep_observation():
            observed = self._known_armor_transfer_slot(armor_slot)
            if observed is not None:
                return not same_window_scope() or _stack_snapshot(observed) != original
            if self._swap_slots_need_observation((endpoint,)):
                return False
            # A direct armor report can remain current across an inventory window change.
            observed = self._damage_descriptors.get(endpoint)
            current = _stack_snapshot(observed)
            return (_valid_transfer_stack(observed) and current != original
                    and current == _stack_snapshot(self._armor_slots.get(armor_slot)))

        def retire_if_disproved(response):
            # Both transfer endpoints belong to the player across cursor windows.
            if (main_after is None or response.result.name != "SUCCESS" or self._game_mode_generation() is not mode
                    or not _valid_transfer_stack(armor_before)
                    or _stack_snapshot(self._armor_slots.get(armor_slot)) != original):
                return
            reply = _exchange_receipt(response, _PLAYER_CONTAINERS, main_slot)
            if reply is None:
                return
            net_id = 0 if reply.item_stack_net_id is None else int(reply.item_stack_net_id.raw_id)
            if (int(reply.amount), net_id) == main_after:
                # A same-state report can precede the transfer confirmed at the other endpoint.
                if same_window_scope():
                    self._window_armor_slots.pop(armor_slot, None)
                    self._unconfirmed_swap_slots.add(endpoint)
                elif _stack_snapshot(self._damage_descriptors.get(endpoint)) == original:
                    # A reopened window owns its own write permissions.
                    self._damage_descriptors.pop(endpoint, None)

        return keep_observation, retire_if_disproved

    def _require_open_armor_window(self):
        if self._request_stream_ended:
            raise ConnectionError("item-stack request stream is closed")
        if self._cursor_window is None:
            raise RuntimeError("open the personal inventory before changing armor")

    async def equip_armor(self, source_slot: int, armor_slot: int, *, timeout: float = 15):
        """Swap a player inventory item with armor slot 0=head, 1=chest, 2=legs, 3=feet.

        Open the personal inventory first: BDS validates the source slot against
        that window and rejects the request with FAILED_TO_VALIDATE_SRC_SLOT when
        no window is open. Return the matching ItemStackResponse; only
        server-provided response slots (or later inventory packets) update the
        observed inventory and armor state.
        """
        if not 0 <= source_slot <= 255:
            raise ValueError("source slot must fit in a byte")
        if not 0 <= armor_slot < 4:
            raise ValueError("armor slot must be between 0 and 3")
        source = self._slots.get(source_slot)
        if source is None or int(source.id) == 0:
            raise ValueError("source slot has no observed item")
        self._require_no_automatic_unequip(armor_slot, source_slot)
        self._require_open_armor_window()

        b = self.packets.protocol.binding
        armor_observed = self._armor_slots.get(armor_slot)
        destination = armor_observed or self.item_or_empty(-1)
        cereal = b.ItemStackRequestCereal

        def slot_info(name, slot, item):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName[name], dynamic_id=None,
                ),
                slot=slot,
                net_id_variant=int(item.net_id_variant or 0),
            )

        source_info = slot_info(
            "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", source_slot, source,
        )
        destination_info = slot_info("ARMOR_CONTAINER", armor_slot, destination)
        # Place into an empty armor slot. Swap when replacing equipped armor.
        placing = int(destination.id) == 0
        action = (
            cereal.PlaceActionData(
                amount=1, source=source_info, destination=destination_info,
            )
            if placing else cereal.SwapActionData(
                source=source_info, destination=destination_info,
            )
        )
        request_id = self._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[action],
            strings_to_filter=[],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        armor_endpoint = _DAMAGE_ARMOR_SLOTS[armor_slot]
        armor_received = False
        main_after = None
        if _valid_transfer_stack(source) and (placing or (
                _valid_transfer_stack(destination) and destination.net_id_variant != source.net_id_variant)):
            remaining = int(source.stack_size) - 1 if placing else int(destination.stack_size)
            resulting_stack = source if placing else destination
            main_after = (remaining, int(resulting_stack.net_id_variant) if remaining else 0)
        keep_armor, retire_armor = self._watch_ordinary_armor_slot(armor_slot, armor_observed, source_slot, main_after)

        def observe(endpoint, item):
            nonlocal armor_received
            if endpoint == armor_endpoint and item is not None:
                armor_received = True

        def apply(response):
            success = response.result.name == "SUCCESS"
            armor_corrected = False
            for container in response.containers or ():
                name = container.full_container_name.name.name
                for slot in container.slots:
                    index = int(slot.slot)
                    if name == "ARMOR_CONTAINER" and index == armor_slot:
                        armor_corrected = True
                        if keep_armor():
                            continue
                        item = source if success else destination
                        current = self._armor_slots.get(index)
                        if current is not armor_observed:
                            updated = _correct_observed_item(b, current, slot)
                        elif not success and int(item.id) == 0 and int(slot.amount) > 0:
                            # Response slots have no item type: do not invent one.
                            updated = None
                        else:
                            updated = _response_item(b, item, item, slot)
                        self._set_armor_slot(index, updated)
                    elif name in (
                        "HOTBAR_CONTAINER", "INVENTORY_CONTAINER",
                        "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER",
                    ) and index == source_slot:
                        item = (source if placing else destination) if success else source
                        current = self._slots.get(index)
                        updated = (_response_item(b, item, item, slot) if current is source
                                   else _correct_observed_item(b, current, slot))
                        self._set_slot(index, updated)
            if success and not armor_corrected and not armor_received and not keep_armor():
                # An accepted equip can omit the destination from its verdict.
                self._damage_descriptors.pop(armor_endpoint, None)
            retire_armor(response)

        return await self._request_item_stack(request, apply, timeout=timeout, _on_slot_observed=observe)

    def _find_empty_main_inventory_destination(self) -> tuple[int | None, bool]:
        known_full = True
        for index in range(_MAIN_INVENTORY_SIZE):
            item = self._slots.get(index)
            if (item is None or self._main_transfer_slot_is_unconfirmed(index) or index in self._drop_key_counts
                    or index in self._count_observation_gaps or self._requests_for_endpoints(((None, index),))
                    or not self._main_slot_agrees_with_equipment(index, _stack_snapshot(item))):
                known_full = False
                continue
            if not item.id and not item.stack_size and not item.net_id_variant:
                return index, False
            if not item.id or not item.stack_size:
                known_full = False
        return None, known_full

    def _empty_main_inventory_destination(self) -> int:
        slot, known_full = self._find_empty_main_inventory_destination()
        if slot is not None:
            return slot
        if known_full:
            raise RuntimeError("the main inventory is full")
        raise RuntimeError("no empty main inventory slot is confirmed")

    def _main_inventory_is_known_full(self) -> bool:
        return (self._find_empty_main_inventory_destination() == (None, True)
                and all(_valid_transfer_stack(self._slots[index]) for index in range(_MAIN_INVENTORY_SIZE)))

    async def unequip_armor(
        self, armor_slot: int | Literal["head", "chest", "legs", "feet"],
        destination_slot: int | None = None, *, timeout: float = 15,
    ):
        """Take equipped armor into an observed empty inventory slot by default.

        Open the personal inventory first: BDS validates the armor slot against
        that window and rejects the request with FAILED_TO_VALIDATE_SRC_SLOT when
        no window is open. An explicit occupied destination swaps the stacks.
        Return the matching BDS ItemStackResponse and apply its armor and
        inventory corrections.
        """
        return await self._unequip_armor(armor_slot, destination_slot, timeout=timeout)

    async def _unequip_armor(self, armor_slot, destination_slot=None, *, timeout,
                            before_write=None, track=None):
        armor_slot = _armor_slot_index(armor_slot)
        automatic = destination_slot is None
        if not automatic and not 0 <= destination_slot <= 255:
            raise ValueError("destination slot must fit in a byte")
        source = self._armor_slots.get(armor_slot)
        if automatic and source is None:
            raise RuntimeError("the armor slot is unobserved")
        if source is None or int(source.id) == 0:
            raise ValueError("armor slot has no observed item")
        self._require_open_armor_window()
        armor_endpoint = ("ARMOR_CONTAINER", armor_slot)
        if automatic:
            if not source.net_id_variant or int(source.stack_size) != 1:
                raise RuntimeError("the armor stack has no confirmed identity or single-item amount")
            if self._requests_for_endpoints((armor_endpoint,)):
                raise RuntimeError("the armor slot has an item-stack request in flight")
            destination_slot = self._empty_main_inventory_destination()
        else:
            self._require_no_automatic_unequip(armor_slot, destination_slot)
        destination_observed = self._slots.get(destination_slot)
        destination = destination_observed or self.item_or_empty(destination_slot)
        inventory_endpoint = (None, destination_slot)
        changed = set()
        if automatic:
            original = {
                armor_endpoint: _stack_snapshot(source),
                inventory_endpoint: _stack_snapshot(destination_observed),
            }

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal

        def slot_info(name, slot, item):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName[name], dynamic_id=None,
                ), slot=slot, net_id_variant=int(item.net_id_variant or 0),
            )

        armor_info = slot_info("ARMOR_CONTAINER", armor_slot, source)
        inventory_info = slot_info(
            "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", destination_slot, destination,
        )
        taking = automatic or int(destination.id) == 0
        main_after = None
        if _valid_transfer_stack(source) and (source.stack_size == 1 if taking else (
                _valid_transfer_stack(destination) and destination.net_id_variant != source.net_id_variant)):
            main_after = (int(source.stack_size), int(source.net_id_variant))
        keep_armor, retire_armor = self._watch_ordinary_armor_slot(armor_slot, source, destination_slot, main_after)
        action = (
            cereal.TakeActionData(
                amount=1, source=armor_info, destination=inventory_info,
            )
            if taking else cereal.SwapActionData(
                source=armor_info, destination=inventory_info,
            )
        )
        request_id = self._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[action], strings_to_filter=[],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )

        if track is not None:
            track(destination_slot, request_id, False)

        def at_write():
            if before_write is not None:
                before_write()
            pending = self._pending_requests[request_id]
            if any(other is not pending for other in self._requests_for_endpoints(pending.endpoints)):
                raise RuntimeError("an armor transfer slot has an item-stack request in flight")
            armor = self._armor_slots.get(armor_slot)
            inventory = self._observed_stack(destination_slot)
            if (self._main_transfer_slot_is_unconfirmed(destination_slot) or destination_slot in self._drop_key_counts
                    or destination_slot in self._count_observation_gaps
                    or _stack_snapshot(armor) != original[armor_endpoint]
                    or inventory != original[inventory_endpoint]
                    or not self._main_slot_agrees_with_equipment(destination_slot, inventory)):
                raise RuntimeError("an armor transfer slot changed before submission")
            if track is not None:
                track(destination_slot, request_id, None)

        def observe(endpoint, item):
            # A slot can change and return to its original descriptor before the reply.
            if _stack_snapshot(item) != original[endpoint]:
                changed.add(endpoint)

        def apply(response):
            if track is not None:
                track(destination_slot, request_id, True, response)
            success = response.result.name == "SUCCESS"
            for container in response.containers or ():
                if before_write is not None and container.full_container_name.dynamic_id is not None:
                    continue
                name = container.full_container_name.name.name
                for slot in container.slots:
                    index = int(slot.slot)
                    if name == "ARMOR_CONTAINER" and index == armor_slot:
                        if keep_armor():
                            continue
                        expected = (destination if not taking else self.item_or_empty(-1)
                                    ) if success else source
                        current = self._armor_slots.get(index)
                        if automatic and (armor_endpoint in changed
                                          or _stack_snapshot(current) != original[armor_endpoint]):
                            continue
                        if not automatic and current is not source:
                            updated = _correct_observed_item(b, current, slot)
                        elif int(expected.id) == 0 and int(slot.amount) > 0:
                            # A correction carries count/net ID, not the item type.
                            updated = None
                        else:
                            updated = _response_item(b, expected, expected, slot)
                        self._set_armor_slot(index, updated)
                    elif (name in (
                        "HOTBAR_CONTAINER", "INVENTORY_CONTAINER",
                        "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER",
                    ) and index == destination_slot):
                        expected = source if success else destination
                        current = self._slots.get(index)
                        if automatic and (inventory_endpoint in changed
                                          or _stack_snapshot(current) != original[inventory_endpoint]):
                            continue
                        if not automatic and current is not destination_observed:
                            updated = _correct_observed_item(b, current, slot)
                        elif (before_write is not None and int(slot.amount) > 0
                              and (slot.item_stack_net_id is None or not int(slot.item_stack_net_id.raw_id))):
                            updated = None
                        elif int(expected.id) == 0 and int(slot.amount) > 0:
                            updated = None
                        else:
                            updated = _response_item(b, expected, expected, slot)
                        if automatic and not self._main_slot_agrees_with_equipment(
                            index, _stack_snapshot(current), correction=_stack_snapshot(updated),
                        ):
                            continue
                        self._set_slot(index, updated)
            retire_armor(response)

        return await self._request_item_stack(
            request, apply, timeout=timeout, _automatic_unequip=automatic,
            _at_write=at_write if automatic else None, _on_slot_observed=observe if automatic else None,
            after_send=None if track is None else lambda: track(destination_slot, request_id, True),
        )

    async def equip_offhand(self, source_slot: int, *, containers, timeout: float = 15):
        """Move an observed inventory stack to the offhand and return the BDS verdict."""
        return await self._offhand_exchange(source_slot, containers, into_offhand=True, timeout=timeout)

    async def unequip_offhand(self, destination_slot: int | None = None, *, containers, amount: int | None = None,
                              timeout: float = 15):
        """Move the observed offhand stack to inventory and return the BDS verdict."""
        if amount is not None and (type(amount) is not int or not 1 <= amount <= 255):
            raise ValueError("amount must be between 1 and 255")
        if amount is not None and destination_slot is None:
            raise ValueError("an explicit amount requires a destination slot")
        return await self._offhand_exchange(
            destination_slot, containers, into_offhand=False, timeout=timeout, take_amount=amount,
        )

    async def _offhand_exchange(self, index: int | None, containers, *, into_offhand: bool, timeout: float,
                                take_amount: int | None = None):
        automatic = index is None and not into_offhand
        if not automatic and (type(index) is not int or not 0 <= index < _MAIN_INVENTORY_SIZE):
            raise ValueError("inventory slot must be between 0 and 35")
        window = containers.window
        if window is None or window.container_type != "INVENTORY":
            raise RuntimeError("open the player inventory screen before changing the offhand")
        if automatic:
            index = self._empty_main_inventory_destination()

        player_item = self._slots.get(index)
        offhand_item = self._offhand_slot
        for label, item in (("inventory", player_item), ("offhand", offhand_item)):
            if item is None:
                raise RuntimeError(f"the {label} slot is unobserved")
            if item.id and (not item.net_id_variant or not item.stack_size):
                raise RuntimeError(f"the {label} stack has no observed identity or amount")

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal

        def slot_info(name, slot, item):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[name], dynamic_id=None),
                slot=slot, net_id_variant=int(item.net_id_variant) if item.id else 0,
            )

        player = slot_info("COMBINED_HOTBAR_AND_INVENTORY_CONTAINER", index, player_item)
        offhand = slot_info(_OFFHAND_CONTAINER, _OFFHAND_REQUEST_SLOT, offhand_item)
        source, destination = (player, offhand) if into_offhand else (offhand, player)
        source_item, destination_item = (player_item, offhand_item) if into_offhand else (offhand_item, player_item)
        if not source_item.id:
            raise ValueError("the source slot is empty")
        exact_take = take_amount is not None
        if destination_item.id and not exact_take:
            action = cereal.SwapActionData(source=source, destination=destination)
        else:
            amount = int(source_item.stack_size) if take_amount is None else take_amount
            if exact_take and amount > source_item.stack_size:
                raise ValueError("amount exceeds the observed offhand stack")
            if not 1 <= amount <= 255:
                raise ValueError("stack amount must be between 1 and 255 for an offhand transfer")
            transfer = cereal.PlaceActionData if into_offhand else cereal.TakeActionData
            action = transfer(amount=amount, source=source, destination=destination)

        request_id = self._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[action], strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )

        checked_take = automatic or exact_take
        player_endpoint = (None, index)
        player_before = _stack_snapshot(player_item)
        offhand_before = _stack_snapshot(offhand_item)
        expected = {player_endpoint: player_before, _DAMAGE_OFFHAND_SLOT: offhand_before}
        changed = set()

        def before_send():
            nonlocal player_item, offhand_item
            if containers.window is not window:
                raise RuntimeError("the player inventory window changed before submission")
            current_player, current_offhand = self._slots.get(index), self._offhand_slot
            if checked_take:
                pending = self._pending_requests[request_id]
                if any(other is not pending for other in self._requests_for_endpoints(pending.endpoints)):
                    raise RuntimeError("an offhand transfer slot has an item-stack request in flight")
                if (_stack_snapshot(current_player) != expected[player_endpoint]
                        or _stack_snapshot(current_offhand) != expected[_DAMAGE_OFFHAND_SLOT]
                        or automatic and (self._main_transfer_slot_is_unconfirmed(index)
                                          or index in self._drop_key_counts)):
                    raise RuntimeError("an offhand transfer slot changed before submission")
                player_item, offhand_item = current_player, current_offhand
            elif current_player is not player_item or current_offhand is not offhand_item:
                raise RuntimeError("an offhand transfer slot changed before submission")
            else:
                for pending in self._requests_for_endpoints((_DAMAGE_OFFHAND_SLOT,)):
                    if pending.submitted and pending.exact_offhand_take:
                        raise RuntimeError("an exact offhand take still has an item-stack request in flight")
                    if pending.submitted and pending.automatic_unequip:
                        raise RuntimeError("an automatic offhand unequip has an item-stack request in flight")

        def observe(endpoint, item):
            # Retain changes even if a later observation restores the original value.
            if _stack_snapshot(item) != expected[endpoint]:
                changed.add(endpoint)

        def slot_unchanged(endpoint, current, original):
            if automatic:
                return endpoint not in changed and _stack_snapshot(current) == expected[endpoint]
            return current is original

        def matches_main_move(receipt):
            if receipt is None:
                return False
            count = int(receipt.amount)
            net_id = 0 if receipt.item_stack_net_id is None else int(receipt.item_stack_net_id.raw_id)
            if not exact_take:
                return ((count, net_id) == (offhand_before.count, offhand_before.net_id or 0)
                        and (count, net_id) != (player_before.count, player_before.net_id or 0))
            if count != player_before.count + take_amount:
                return False
            if player_before.count:
                return net_id == player_before.net_id
            return (net_id == offhand_before.net_id) == (take_amount == offhand_before.count)

        def apply(response):
            # The matching verdict still belongs to the player's slots after the screen closes.
            success = response.result.name == "SUCCESS"
            offhand_after = offhand_item if exact_take else player_item
            player_after = player_item if exact_take and player_item.id else offhand_item

            def corrected(original, replacement, slot):
                if not success:
                    return _correct_observed_item(b, original, slot)
                if slot.amount and not replacement.id:
                    return None
                return _response_item(b, replacement, replacement, slot)

            offhand_receipt = _exchange_receipt(response, (_OFFHAND_CONTAINER,), _OFFHAND_REQUEST_SLOT)
            if offhand_receipt is not None and slot_unchanged(_DAMAGE_OFFHAND_SLOT, self._offhand_slot, offhand_item):
                self._set_offhand_slot(corrected(offhand_item, offhand_after, offhand_receipt))
            for container in response.containers or ():
                name = container.full_container_name.name.name
                for slot in container.slots:
                    # Preserve typed observations received before the matching verdict.
                    if (name in _PLAYER_CONTAINERS and slot.slot == index
                            and slot_unchanged(player_endpoint, self._slots.get(index), player_item)):
                        self._set_slot(index, corrected(player_item, player_after, slot))

            if (success and _DAMAGE_OFFHAND_SLOT not in changed and _valid_transfer_stack(offhand_item)
                    and _stack_snapshot(self._offhand_slot) == offhand_before):
                if offhand_receipt is None:
                    disproved = matches_main_move(_exchange_receipt(response, _PLAYER_CONTAINERS, index))
                else:
                    net_id = offhand_receipt.item_stack_net_id
                    disproved = (int(offhand_receipt.amount), 0 if net_id is None else int(net_id.raw_id)) != (
                        offhand_before.count, offhand_before.net_id or 0,
                    )
                if disproved:
                    # The repeated pre-request report is still readable but cannot authorize another write.
                    self._unconfirmed_swap_slots.add(_DAMAGE_OFFHAND_SLOT)

        return await self._request_item_stack(
            request, apply, timeout=timeout,
            before_send=None if checked_take else before_send, _at_write=before_send if checked_take else None,
            _on_slot_observed=observe,
            _automatic_unequip=automatic, _exact_offhand_take=exact_take,
        )

    def _known_main_transfer_slot(self, index):
        item = self._slots.get(index)
        if (not self._main_transfer_slot_is_unconfirmed(index) and index not in self._count_observation_gaps
                and _valid_transfer_stack(item)
                and _stack_snapshot(item) == _stack_snapshot(self.item_or_empty(index))):
            return item
        return None

    def _known_armor_transfer_slot(self, index):
        item = self._armor_slots.get(index)
        if (_valid_transfer_stack(item)
                and self._window_armor_slots.get(index) == (_stack_snapshot(item), self._game_mode_generation())
                and not self._swap_slots_need_observation((_DAMAGE_ARMOR_SLOTS[index],))):
            return item
        return None

    def _known_offhand_transfer_slot(self):
        if (_valid_transfer_stack(self._offhand_slot)
                and not self._swap_slots_need_observation((_DAMAGE_OFFHAND_SLOT,))):
            return self._offhand_slot
        return None

    def _write_cursor_armor_correction(self, index, item):
        self._set_armor_slot(index, item)
        self._window_armor_slots[index] = (_stack_snapshot(item), self._game_mode_generation())

    def _invalidate_cursor_peer(self, endpoint, crafting):
        if crafting is None:
            self._unconfirmed_swap_slots.add(endpoint)
        else:
            crafting._invalidate_grid_slot(endpoint.slot)

    def _retire_repeated_cursor(self, window, before):
        # A report can arrive after submission and still describe the old stack.
        if self._cursor_window is window and _stack_snapshot(self._cursor_item) == before:
            self._cursor_item = None

    def _settle_cursor_verdict(self, window, before, response, apply_pair, disproves_cursor):
        try:
            apply_pair(response)
        finally:
            # A cursor correction can disprove a repeated report even when the
            # peer can no longer settle. It cannot reconstruct either stack.
            if self._cursor_window is window and response.result.name == "SUCCESS":
                receipt = _single_cursor_receipt(response)
                if receipt is not None and disproves_cursor(receipt):
                    self._retire_repeated_cursor(window, before)

    def _retire_disproved_cursor_observations(self, endpoints, before, current, after, reported, *, crafting):
        # A report can arrive after submission and still describe the pre-request stack.
        cursor_stale, peer_stale = (
            endpoint in reported and old == latest and latest != confirmed
            for endpoint, old, latest, confirmed in zip(endpoints, before, current, after, strict=True)
        )
        if cursor_stale:
            self._cursor_item = None
        if peer_stale:
            self._invalidate_cursor_peer(endpoints[1], crafting)

    def _settle_offhand_click_without_pair(self, endpoints, before, offhand_after, reported, *,
                                         cursor_current, conflicted):
        # The offhand outlives its cursor window. Only a complete matching receipt
        # can reconstruct it, and a newer typed report keeps its own authority.
        current = tuple(map(_stack_snapshot, (
            self._cursor_item if cursor_current else None, self._offhand_slot,
        )))
        self._retire_disproved_cursor_observations(
            endpoints, before, current, (None, _stack_snapshot(offhand_after)), reported, crafting=None,
        )
        if offhand_after is not None and not conflicted and endpoints[1] not in reported and current[1] == before[1]:
            self._set_offhand_slot(offhand_after)
            self._unconfirmed_swap_slots.discard(endpoints[1])

    async def swap_cursor_with_inventory(self, window, slot: int, *, timeout: float = 15, _workstation_is_current=None):
        if type(slot) is not int or not 0 <= slot < _MAIN_INVENTORY_SIZE:
            raise ValueError("slot must be a main inventory slot within 0..35")
        if not isfinite(timeout) or timeout < 0:
            raise ValueError("timeout must be finite and nonnegative")
        workbench = (window is not None and window.container_type == "WORKBENCH"
                     and window.position is not None and window.entity_unique_id == -1)
        personal = window is not None and window.container_type == "INVENTORY" and self._cursor_window is window
        workstation = (self.packets.protocol.number == 2225 and _workstation_is_current is not None
                       and _workstation_is_current())
        if not _supports_feature(self.packets.protocol.number, "ordinary_survival_actions") or not (workbench or personal or workstation):
            raise RuntimeError("open an observed supported workbench, personal inventory or survival "
                               "workstation before swapping the cursor")
        return await self._swap_cursor_with_slot(window, slot, timeout=timeout, window_check=_workstation_is_current)

    async def _swap_cursor_with_slot(self, window, slot: int, *, timeout: float, containers=None, crafting=None,
                                     armor=False, offhand=False, window_check=None, deadline=None, allow_same_item=False,
                                     validate_at_write: Callable[[], None] | None = None):
        cursor_endpoint = (id(window), 0)
        peer_index = _OFFHAND_REQUEST_SLOT if offhand else slot
        loop = asyncio.get_running_loop()
        if deadline is None and containers is not None:
            deadline = loop.time() + timeout
        if crafting is not None:
            peer_domains = ("CRAFTING_INPUT_CONTAINER",)
            peer_endpoint = _CraftingGridEndpoint(id(window), slot, personal=window.container_type == "INVENTORY")

            def known_peer(index):
                return crafting._known_grid_slot(window, index)
        elif armor:
            peer_domains = (_ARMOR_CONTAINER,)
            peer_endpoint = _DAMAGE_ARMOR_SLOTS[slot]
            known_peer = self._known_armor_transfer_slot
        elif offhand:
            peer_domains = (_OFFHAND_CONTAINER,)
            peer_endpoint = _DAMAGE_OFFHAND_SLOT

            def known_peer(index):
                return self._known_offhand_transfer_slot()
        elif containers is None:
            peer_domains = _PLAYER_CONTAINERS
            peer_endpoint = (None, slot)
            known_peer = self._known_main_transfer_slot
        else:
            peer_domains = ("LEVEL_ENTITY_CONTAINER",)
            layout = containers._layout_token
            width = containers._ordinary_chest_width(window)
            peer_endpoint = containers._block_transfer_endpoint(slot)
            known_peer = containers._known_container_cursor_slot
        main_peer = peer_domains == _PLAYER_CONTAINERS

        def window_is_current():
            return self._cursor_window is window and (window_check is None or window_check()) and (containers is None or (
                width is not None and containers._layout_token is layout
                and containers._ordinary_chest_width(window) == width
                and peer_endpoint is not None and containers._block_transfer_endpoint(slot) == peer_endpoint
            ))

        def cursor_scope_is_current():
            # Survival authorizes the write. Afterwards the cursor belongs to the window generation.
            return self._cursor_window is window if offhand else window_is_current()

        if not window_is_current():
            raise RuntimeError("cursor swap window is no longer current")

        endpoints = (cursor_endpoint, peer_endpoint)
        if self._requests_for_endpoints(endpoints):
            raise RuntimeError("a cursor swap slot has an unsettled item-stack request")
        originals = (self._cursor_item, known_peer(slot))
        if any(not _valid_transfer_stack(item) or not item.id for item in originals):
            raise RuntimeError("cursor swap requires two observed occupied slots with valid stack network IDs")
        snapshots = tuple(map(_stack_snapshot, originals))
        if snapshots[0].item_id == snapshots[1].item_id and not allow_same_item:
            raise ValueError("cursor swap slots must contain different item types")
        if snapshots[0].net_id == snapshots[1].net_id:
            raise RuntimeError("cursor swap requires distinct stack network IDs")

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        source, destination = (
            cereal.SlotInfoData(full_container_name=b.FullContainerName(name=b.ContainerEnumName[domain]),
                                slot=index, net_id_variant=item.net_id)
            for domain, index, item in zip((_CURSOR_CONTAINER, peer_domains[0]), (0, peer_index), snapshots, strict=True)
        )
        request_id = self._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[cereal.SwapActionData(source=source, destination=destination)],
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        observations = {}
        original_window_main_report = None
        conflicted = False

        def at_write():
            if deadline is not None and loop.time() >= deadline:
                raise TimeoutError
            if not window_is_current():
                raise _InventoryMoveNotSubmitted("cursor swap window changed before submission")
            own = self._pending_requests[request_id]
            if any(pending is not own for pending in self._requests_for_endpoints(endpoints)):
                raise _InventoryMoveNotSubmitted("a cursor swap slot has an unsettled item-stack request")
            current = (self._cursor_item, known_peer(slot))
            if any(item is not original or _stack_snapshot(item) != snapshot
                   for item, original, snapshot in zip(current, originals, snapshots, strict=True)):
                raise _InventoryMoveNotSubmitted("cursor swap slots changed before submission")
            if validate_at_write is not None:
                validate_at_write()
            self._cursor_item = None
            self._invalidate_cursor_peer(peer_endpoint, crafting)

        def mark_conflict():
            nonlocal conflicted
            conflicted = True

        def observe(endpoint, item):
            nonlocal original_window_main_report
            if main_peer and endpoint == peer_endpoint and self._cursor_window is window:
                original_window_main_report = self._slots.get(slot)
            if cursor_scope_is_current() or (offhand and endpoint == peer_endpoint):
                snapshot = _stack_snapshot(item)
                if endpoint in observations and observations[endpoint] != snapshot:
                    mark_conflict()
                observations[endpoint] = snapshot

        def confirms_snapshot(receipt, snapshot):
            return (receipt is not None and receipt.amount == snapshot.count and receipt.item_stack_net_id is not None
                    and int(receipt.item_stack_net_id.raw_id) == snapshot.net_id)

        def matching_receipts(response, peer_receipt):
            if containers is not None or crafting is not None or armor or offhand:
                groups = response.containers or ()
                if len(groups) != 2 or any(len(group.slots) != 1 for group in groups):
                    return None
            receipts = (_exchange_receipt(response, (_CURSOR_CONTAINER,), 0), peer_receipt)
            for opposite, snapshot, receipt in zip(originals[::-1], snapshots[::-1], receipts, strict=True):
                if _stack_snapshot(opposite) != snapshot or not confirms_snapshot(receipt, snapshot):
                    return None
            return receipts

        def apply_pair(response):
            current_window = cursor_scope_is_current()
            if response.result.name != "SUCCESS" or (not current_window and not (offhand or main_peer)):
                return
            # A main-inventory alias can make the receipt ambiguous without confirming the requested domain.
            peer_receipt = _exchange_receipt(response, peer_domains, peer_index, required_name=peer_domains[0])
            # The physical main slot can retain a repeated report after the cursor window closes.
            # A fresh full descriptor, including an identical re-report, replaces that report object.
            if (original_window_main_report is not None and self._slots.get(slot) is original_window_main_report
                    and _stack_snapshot(original_window_main_report) == snapshots[1]
                    and confirms_snapshot(peer_receipt, snapshots[0])):
                self._invalidate_cursor_peer(peer_endpoint, crafting)
            if not current_window and not offhand:
                return
            receipts = matching_receipts(response, peer_receipt)
            if offhand and (receipts is None or not current_window):
                offhand_after = None if receipts is None else _response_item(b, originals[0], originals[0], receipts[1])
                self._settle_offhand_click_without_pair(
                    endpoints, snapshots, offhand_after, observations, cursor_current=current_window, conflicted=conflicted,
                )
                return
            if receipts is None:
                return
            transferred = snapshots[::-1]
            if armor:
                peer_current = self._armor_slots.get(slot)
                peer_unobserved = originals[1]
            elif offhand:
                peer_current = self._offhand_slot
                peer_unobserved = originals[1]
            elif crafting is None:
                peer_slots = self._slots if containers is None else containers._slots
                peer_current = peer_slots.get(slot)
                peer_unobserved = originals[1]
            else:
                peer_current = crafting._grid_slot(window, slot)
                peer_unobserved = None
            current = (self._cursor_item, peer_current)
            current_snapshots = tuple(map(_stack_snapshot, current))
            self._retire_disproved_cursor_observations(
                endpoints, snapshots, current_snapshots, transferred, observations, crafting=crafting,
            )
            if conflicted:
                return
            unchanged = (None, peer_unobserved)
            updates = {}
            for endpoint, item, snapshot, previous, opposite, final, receipt in zip(
                endpoints, current, current_snapshots, unchanged, originals[::-1], transferred, receipts, strict=True,
            ):
                if snapshot == final:
                    continue
                if endpoint in observations or item is not previous:
                    return
                updates[endpoint] = _response_item(b, opposite, opposite, receipt)
            before = None
            if peer_endpoint in updates:
                if crafting is not None:
                    crafting._set_grid_slot(slot, updates[peer_endpoint])
                elif armor:
                    self._write_cursor_armor_correction(slot, updates[peer_endpoint])
                elif offhand:
                    self._set_offhand_slot(updates[peer_endpoint])
                elif containers is None:
                    self._set_slot(slot, updates[peer_endpoint])
                else:
                    before = {} if containers._slot_observers else None
                    containers._write_window_correction(slot, updates[peer_endpoint], before)
            if cursor_endpoint in updates:
                self._cursor_item = updates[cursor_endpoint]
            self._unconfirmed_swap_slots.discard(peer_endpoint)
            if containers is not None:
                containers._notify_slot_changes(window, before)

        def disproves_cursor(receipt):
            return confirms_snapshot(receipt, snapshots[1])

        def apply(response):
            self._settle_cursor_verdict(window, snapshots[0], response, apply_pair, disproves_cursor)

        return await self._request_item_stack(
            request, apply, timeout=timeout if deadline is None else max(0, deadline - loop.time()),
            _endpoints=frozenset(endpoints), _at_write=at_write,
            _range_step=True, _exclusive_exchange=True,
            _on_unconfirmed=mark_conflict, _on_slot_observed=observe, _on_failed_submission=mark_conflict,
        )

    async def _move_cursor_step(self, window, index, amount, *, take, peer_item, cursor_item, timeout,
                                window_is_current, on_submitted=None, on_confirmed=None, containers=None,
                                crafting=None, armor=False, offhand=False, furnace=False, deadline=None, strict=False,
                                require_stack_identity=False,
                                validate_at_write: Callable[[], None] | None = None):
        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        loop = asyncio.get_running_loop()
        workstation_slot = containers is not None and (furnace or window.container_type == "BREWING_STAND")
        furnace_input = furnace and containers is not None and index == 0
        furnace_return = furnace and containers is None
        furnace_result_take = furnace and containers is not None and window.container_type == "FURNACE" and index == 2 and take
        peer_index = _OFFHAND_REQUEST_SLOT if offhand else index
        if crafting is not None:
            peer_domains = ("CRAFTING_INPUT_CONTAINER",)
            peer_endpoint = _CraftingGridEndpoint(id(window), index, personal=window.container_type == "INVENTORY")

            def known_peer(slot):
                return crafting._known_grid_slot(window, slot)
        elif armor:
            peer_domains = (_ARMOR_CONTAINER,)
            peer_endpoint = _DAMAGE_ARMOR_SLOTS[index]
            known_peer = self._known_armor_transfer_slot
        elif offhand:
            peer_domains = (_OFFHAND_CONTAINER,)
            peer_endpoint = _DAMAGE_OFFHAND_SLOT

            def known_peer(slot):
                return self._known_offhand_transfer_slot()
        elif containers is None:
            peer_domains = _PLAYER_CONTAINERS
            peer_endpoint = (None, index)
            known_peer = self._known_main_transfer_slot
        else:
            peer_domains = ((containers._container_slot_name(window, index),) if workstation_slot
                            else ("LEVEL_ENTITY_CONTAINER",))
            peer_endpoint = containers._block_transfer_endpoint(index)
            known_peer = containers._known_container_cursor_slot
        if peer_endpoint is None:
            raise _InventoryMoveNotSubmitted("window_changed")
        cursor_endpoint = (id(window), 0)
        endpoints = (cursor_endpoint, peer_endpoint)
        originals = (_stack_snapshot(cursor_item), _stack_snapshot(peer_item))
        expected = dict(zip(endpoints, originals, strict=True))
        preserve_observations = window.container_type == "INVENTORY" or strict
        required_peer_domain = peer_domains[0] if preserve_observations else None
        observations = {}
        observed_input_after_move = None
        input_count_after_move = int(peer_item.stack_size) + (-amount if take else amount)
        overlapped = False

        def is_current():
            return window_is_current() and (containers is None or containers._block_transfer_endpoint(index) == peer_endpoint)

        def observed_peer():
            if crafting is not None:
                return crafting._grid_slot(window, index)
            if armor:
                return self._armor_slots.get(index)
            if offhand:
                return self._offhand_slot
            return self._slots.get(index) if containers is None else containers._slots.get(index)

        def write_peer(updated):
            self._unconfirmed_swap_slots.discard(peer_endpoint)
            if crafting is not None:
                crafting._set_grid_slot(index, updated)
            elif armor:
                self._write_cursor_armor_correction(index, updated)
            elif offhand:
                self._set_offhand_slot(updated)
            elif containers is None:
                self._set_slot(index, updated)
            else:
                before = {} if containers._slot_observers else None
                containers._write_window_correction(index, updated, before)
                containers._notify_slot_changes(window, before)

        def slot_info(container, slot, item):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(name=b.ContainerEnumName[container]),
                slot=slot, net_id_variant=int(item.net_id_variant or 0),
            )

        peer = slot_info(peer_domains[0], peer_index, peer_item)
        cursor = slot_info(_CURSOR_CONTAINER, 0, cursor_item)
        action_type = cereal.TakeActionData if take else cereal.PlaceActionData
        source, destination = (peer, cursor) if take else (cursor, peer)
        request_id = self._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[action_type(amount=amount, source=source, destination=destination)],
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )

        def at_write():
            if deadline is not None and loop.time() >= deadline:
                raise TimeoutError
            if not is_current():
                raise _InventoryMoveNotSubmitted("window_changed")
            own = self._pending_requests[request_id]
            if (self._has_submitted_request(endpoints, except_request=own)
                    or (strict and any(request is not own for request in self._requests_for_endpoints(endpoints)))
                    or _stack_snapshot(known_peer(index)) != expected[peer_endpoint]
                    or _stack_snapshot(self._cursor_item) != expected[cursor_endpoint]):
                raise _InventoryMoveNotSubmitted("unconfirmed")
            if validate_at_write is not None:
                validate_at_write()
            # The request may change both slots before the next authoritative report.
            self._cursor_item = None
            self._invalidate_cursor_peer(peer_endpoint, crafting)
            if on_submitted is not None:
                on_submitted(request_id)

        def observe(endpoint, item):
            nonlocal observed_input_after_move
            snapshot = _stack_snapshot(item)
            # Keep unchanged reports for invalidation if the pair cannot be reconciled.
            observations[endpoint] = (observations.get(endpoint, False) or preserve_observations
                                      or snapshot != expected[endpoint])
            if furnace_return and snapshot == expected[endpoint] and is_current():
                # A repeated pre-write report cannot settle this transfer, even if its window closes.
                if endpoint == cursor_endpoint:
                    self._cursor_item = None
                else:
                    self._invalidate_cursor_peer(peer_endpoint, crafting)
            if furnace_input and endpoint == peer_endpoint:
                if not _valid_transfer_stack(item):
                    observed_input_after_move = None
                elif item.stack_size == input_count_after_move:
                    observed_input_after_move = snapshot

        def mark_overlap():
            nonlocal overlapped
            overlapped = True
            if (not strict and is_current() and (cursor_endpoint not in observations
                    or _stack_snapshot(self._cursor_item) == expected[cursor_endpoint])):
                self._cursor_item = None

        def resolve_move(peer_receipt, cursor_receipt, groups):
            if (peer_receipt is None or cursor_receipt is None
                    or (strict and (len(groups) != 2 or any(len(group.slots) != 1 for group in groups)))):
                return None
            peer_delta = int(peer_receipt.amount) - int(peer_item.stack_size)
            cursor_delta = int(cursor_receipt.amount) - int(cursor_item.stack_size)
            moved = cursor_delta if take else peer_delta
            if peer_delta + cursor_delta != 0 or not 0 < moved <= amount or (take and moved != amount):
                return None
            source_item = peer_item if take else cursor_item
            restricted_slot = crafting is not None or armor or offhand or workstation_slot or furnace_return
            if restricted_slot and not furnace_return and moved != amount:
                return None
            if restricted_slot or require_stack_identity:
                source_row, target_row = ((peer_receipt, cursor_receipt) if take else (cursor_receipt, peer_receipt))
                target_item = cursor_item if take else peer_item
                if _confirmed_move_amount(source_item, target_item, source_row, target_row, amount) is None:
                    return None
            return (moved, _response_item(b, peer_item, source_item, peer_receipt),
                    _response_item(b, cursor_item, source_item, cursor_receipt))

        def retire_conflicting_result_ids(peer, cursor):
            other_slots = (*self._slots.values(), *(stack for slot, stack in containers._slots.items() if slot != index))
            cursor_conflict = _stack_id_in_use(cursor, (*other_slots, peer))
            peer_conflict = _stack_id_in_use(peer, (*other_slots, cursor))
            if cursor_conflict and _stack_id_in_use(self._cursor_item, (cursor,)):
                self._cursor_item = None
            if peer_conflict and _stack_id_in_use(known_peer(index), (peer,)):
                self._invalidate_cursor_peer(peer_endpoint, crafting)
            return cursor_conflict or peer_conflict

        def apply_pair(response):
            current_window = self._cursor_window is window if offhand else is_current()
            if not current_window and not offhand:
                return
            observed_cursor = self._cursor_item
            if not preserve_observations and not overlapped:
                self._cursor_item = None
            peer_receipt = _exchange_receipt(response, peer_domains, peer_index, required_name=required_peer_domain)
            if response.result.name != "SUCCESS":
                # A rejection alone does not verify the cached peer slot.
                # A full description received while pending has already cleared the mark.
                if (crafting is None and not armor and not offhand and not overlapped
                        and peer_endpoint in self._unconfirmed_swap_slots
                        and peer_receipt is not None and not observations.get(peer_endpoint)):
                    corrected = _correct_observed_item(b, observed_peer(), peer_receipt)
                    if corrected is not None:
                        write_peer(corrected)
                return
            cursor_receipt = _exchange_receipt(response, (_CURSOR_CONTAINER,), 0)
            move = resolve_move(peer_receipt, cursor_receipt, response.containers or ())
            moved, peer_after, cursor_after = move if move is not None else (None, None, None)
            if offhand and (move is None or not current_window):
                self._settle_offhand_click_without_pair(
                    endpoints, originals, peer_after, observations, cursor_current=current_window, conflicted=overlapped,
                )
                return
            current = (_stack_snapshot(observed_cursor), _stack_snapshot(observed_peer()))
            confirmed = (_stack_snapshot(cursor_after), _stack_snapshot(peer_after))
            # A complete verdict can identify an input state observed before a later report.
            # Smelting can make that newer report look exactly like the pre-click stack.
            retain_input = (not overlapped and observed_input_after_move is not None
                            and observed_input_after_move == confirmed[1] and current[1] == originals[1])
            if workstation_slot:
                # A workstation can update the peer independently. A receipt row can still disprove a re-report.
                disproved = set()
                for endpoint, old, receipt in zip(endpoints, originals, (cursor_receipt, peer_receipt), strict=True):
                    if not observations.get(endpoint):
                        continue
                    if receipt is None:
                        # An input update can be from smelting; it cannot validate a repeated
                        # pre-click description on the other end of a one-sided verdict.
                        if furnace_input:
                            disproved.add(endpoint)
                        continue
                    net_id = receipt.item_stack_net_id
                    count_and_id = int(receipt.amount), 0 if net_id is None else int(net_id.raw_id)
                    if count_and_id != (old.count, old.net_id or 0):
                        disproved.add(endpoint)
                if retain_input:
                    disproved.discard(peer_endpoint)
                if disproved:
                    self._retire_disproved_cursor_observations(
                        endpoints, originals, current, (None, None), disproved, crafting=crafting,
                    )
            if move is None:
                if require_stack_identity:
                    self._retire_disproved_cursor_observations(
                        endpoints, originals, current, confirmed, observations, crafting=crafting,
                    )
                if furnace_result_take:
                    retire_conflicting_result_ids(known_peer(index), self._cursor_item)
                return
            reported = observations.keys() - {peer_endpoint} if retain_input else observations
            if overlapped or any(observations.get(endpoint) and latest != final
                                 for endpoint, latest, final in zip(endpoints, current, confirmed, strict=True)
                                 if endpoint in reported):
                self._retire_disproved_cursor_observations(
                    endpoints, originals, current, confirmed, reported, crafting=crafting,
                )
                if (not preserve_observations and cursor_endpoint in observations
                        and current[0] != originals[0] and observed_cursor is not None):
                    self._cursor_item = observed_cursor
                if furnace_result_take:
                    retire_conflicting_result_ids(known_peer(index), self._cursor_item)
                return
            # Retained endpoints agree with the corrections here. A whole take vacates the result slot.
            if furnace_result_take and retire_conflicting_result_ids(peer_after, cursor_after):
                return
            if (crafting is None and not armor and not offhand and not workstation_slot) or cursor_endpoint not in observations:
                self._cursor_item = cursor_after
            if (crafting is None and not armor and not offhand and not workstation_slot) or peer_endpoint not in observations:
                write_peer(peer_after)
            if on_confirmed is not None:
                on_confirmed(moved, _stack_snapshot(cursor_after))

        def disproves_cursor(receipt):
            before, peer_before = originals
            delta = int(receipt.amount) - before.count
            net_id = None if receipt.item_stack_net_id is None else int(receipt.item_stack_net_id.raw_id)
            if not take:
                return 0 < -delta <= amount and (not receipt.amount or net_id == before.net_id)
            if delta != amount:
                return False
            if before.count:
                return net_id == before.net_id
            return (net_id == peer_before.net_id) == (amount == peer_before.count)

        def apply(response):
            self._settle_cursor_verdict(window, originals[0], response, apply_pair, disproves_cursor)

        return await self._request_item_stack(
            request, apply, timeout=timeout if deadline is None else max(0, deadline - loop.time()),
            _endpoints=frozenset(endpoints), _range_step=True, _exclusive_exchange=True,
            _on_unconfirmed=mark_overlap, _on_slot_observed=observe, _at_write=at_write,
            _on_failed_submission=mark_overlap,
        )

    async def move_item(
        self, source_slot: int, destination_slot: int, amount: int = 1, *, timeout: float = 15, _queued: bool = False,
        _on_confirmed=None, _expected_slots: tuple[HeldItemStack, HeldItemStack] | None = None,
        _window_is_current: Callable[[], bool] | None = None, _on_range_confirmed: Callable[[int], None] | None = None,
        _at_write: Callable[[], None] | None = None,
    ):
        """Place part or all of an observed stack in another player inventory slot.

        Return the matching BDS ItemStackResponse; only its corrections or later
        server inventory packets change observed counts and stack IDs.
        """
        if not 0 <= source_slot <= 255 or not 0 <= destination_slot <= 255:
            raise ValueError("inventory slots must fit in a byte")
        if not 1 <= amount <= 255:
            raise ValueError("amount must be between 1 and 255")
        endpoints = frozenset(((None, source_slot), (None, destination_slot)))
        if _expected_slots is not None and self._requests_for_endpoints(endpoints):
            return None
        source = self._slots.get(source_slot)
        if source is None or int(source.id) == 0:
            raise ValueError("source slot has no observed item")
        destination_observed = self._slots.get(destination_slot)
        destination = self.item_or_empty(destination_slot)

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal

        def slot_info(slot, item):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName.COMBINED_HOTBAR_AND_INVENTORY_CONTAINER,
                    dynamic_id=None,
                ),
                slot=slot, net_id_variant=int(item.net_id_variant or 0),
            )

        request_id = self._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[cereal.PlaceActionData(
                amount=amount,
                source=slot_info(source_slot, source),
                destination=slot_info(destination_slot, destination),
            )],
            strings_to_filter=[],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )

        if _expected_slots is not None:
            return await self._move_range_step(
                request, source_slot, destination_slot, amount, timeout=timeout, expected=_expected_slots,
                endpoints=endpoints, window_is_current=_window_is_current, on_confirmed=_on_range_confirmed,
            )

        def apply(response):
            for container in response.containers or ():
                if container.full_container_name.name.name not in (
                    "HOTBAR_CONTAINER", "INVENTORY_CONTAINER",
                    "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER",
                ):
                    continue
                for slot in container.slots:
                    index = int(slot.slot)
                    if index not in (source_slot, destination_slot):
                        continue
                    current = self._slots.get(index)
                    original = source if index == source_slot else destination_observed
                    if current is not original:
                        self._set_slot(index, _correct_observed_item(b, current, slot))
                        continue
                    if index == source_slot:
                        before = fallback = source
                    else:
                        before = destination
                        fallback = source if response.result.name == "SUCCESS" else destination
                    updated = (
                        None if int(slot.amount) > 0
                        and int(before.id) == int(fallback.id) == 0
                        else _response_item(b, before, fallback, slot)
                    )
                    self._set_slot(index, updated)
            if _on_confirmed is not None and response.result.name == "SUCCESS":
                _on_confirmed()

        return await self._request_item_stack(request, apply, timeout=timeout, queued=_queued, _at_write=_at_write)

    async def _move_range_step(self, request, source, destination, amount, *, timeout, expected, endpoints,
                               window_is_current, on_confirmed):
        """Protect the two range endpoints from unrelated observations and late verdicts."""
        b = self.packets.protocol.binding
        request_id = int(request.client_request_id.raw_id)
        originals = {}
        observed_changes = set()
        observed_counts = {}
        uncertain = False

        def at_write():
            if not window_is_current():
                raise _InventoryMoveNotSubmitted("window_changed")
            own_request = self._pending_requests[request_id]
            if any(pending is not own_request for pending in self._requests_for_endpoints(endpoints)):
                raise _InventoryMoveNotSubmitted("unconfirmed")
            slots = (source, destination)
            if (any(self._main_transfer_slot_is_unconfirmed(index) for index in slots)
                    or tuple(self._observed_stack(index) for index in slots) != expected
                    or tuple(_stack_snapshot(self.item_or_empty(index)) for index in slots) != expected):
                raise RuntimeError("inventory transfer slots changed before submission")
            originals.update((index, self._slots[index]) for index in slots)
            own_request.superseded_by_main_inventory = superseded_by_main_inventory

        def superseded_by_main_inventory():
            # A complete snapshot can repeat the request's original stack IDs before its verdict.
            current = self._slots.get(source), self._slots.get(destination)
            return all(map(_valid_transfer_stack, current)) and any(
                int(item.net_id_variant or 0) != (original.net_id or 0)
                for item, original in zip(current, expected, strict=True)
            )

        def mark_uncertain():
            nonlocal uncertain
            uncertain = True

        def mark_failed_submission():
            self._unconfirmed_swap_slots.update(endpoints)

        def observe(endpoint, item):
            index = endpoint[1]
            before, current = _stack_snapshot(originals[index]), _stack_snapshot(item)
            if current == before:
                if self._pending_requests[request_id].has_failed_submission():
                    self._unconfirmed_swap_slots.add(endpoint)
                return
            observed_changes.add(index)
            if current is None or not before.net_id or current.net_id != before.net_id:
                return
            if replace(before, count=current.count) != current or observed_counts.setdefault(index, current.count) != current.count:
                mark_uncertain()

        def apply(response):
            failed_submission = self._pending_requests[request_id].has_failed_submission()
            if response.result.name != "SUCCESS":
                if failed_submission:
                    self._unconfirmed_swap_slots.difference_update(endpoints)
                return
            if not window_is_current():
                return
            source_receipt = _exchange_receipt(response, _PLAYER_CONTAINERS, source)
            destination_receipt = _exchange_receipt(response, _PLAYER_CONTAINERS, destination)
            if source_receipt is None or destination_receipt is None:
                self._unconfirmed_transfer_slots.update((source, destination))
                return
            moved = expected[0].count - int(source_receipt.amount)
            destination_id = int(destination_receipt.item_stack_net_id.raw_id) if destination_receipt.amount else None
            if (not 0 < moved <= amount or moved != int(destination_receipt.amount) - expected[1].count
                    or (source_receipt.amount and int(source_receipt.item_stack_net_id.raw_id) != expected[0].net_id)
                    or (expected[1].count and destination_id != expected[1].net_id)
                    or (source_receipt.amount and not expected[1].count and destination_id == expected[0].net_id)):
                self._unconfirmed_transfer_slots.update((source, destination))
                return
            corrections = {}
            for index, slot in ((source, source_receipt), (destination, destination_receipt)):
                original = originals[index]
                observed = observed_counts.get(index)
                if observed is not None and (observed != int(slot.amount) or (
                    slot.item_stack_net_id is not None
                    and int(slot.item_stack_net_id.raw_id) != int(original.net_id_variant or 0)
                )):
                    mark_uncertain()
                current = self._observed_stack(index)
                corrected = _response_item(b, original, originals[source], slot)
                after = _stack_snapshot(corrected)
                if index not in observed_changes and current == _stack_snapshot(original):
                    corrections[index] = corrected
                elif current != after:
                    mark_uncertain()
            # A correction may leave a newer description at either endpoint in place.
            slots_after = self._slots | corrections
            for index in (source, destination):
                if _stack_id_in_use(slots_after.get(index), (stack for other, stack in slots_after.items() if other != index)):
                    self._unconfirmed_transfer_slots.update((source, destination))
                    return
            for index, corrected in corrections.items():
                self._set_slot(index, corrected)
            if failed_submission:
                self._unconfirmed_swap_slots.difference_update(endpoints)
            elif not uncertain and on_confirmed is not None:
                on_confirmed(moved)

        return await self._request_item_stack(
            request, apply, timeout=timeout, _endpoints=endpoints, _range_step=True,
            _on_unconfirmed=mark_uncertain, _on_slot_observed=observe, _at_write=at_write,
            _on_failed_submission=mark_failed_submission,
        )

    async def swap_items(
        self, source_slot: int, destination_slot: int, *, timeout: float = 15, _queued: bool = False,
        _on_confirmed=None, _at_write: Callable[[], None] | None = None,
        _checked_window: Callable[[], bool] | None = None,
    ):
        """Swap two inventory slots; reconcile only the matching BDS response slots.

        Both occupied and empty destinations are legal. A response without slot
        corrections is a verdict, not an independently observed item swap.
        """
        if not 0 <= source_slot <= 255 or not 0 <= destination_slot <= 255:
            raise ValueError("inventory slots must fit in a byte")

        source_observed = self._slots.get(source_slot)
        destination_observed = self._slots.get(destination_slot)
        source = self.item_or_empty(source_slot)
        destination = self.item_or_empty(destination_slot)
        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal

        def slot_info(index, item):
            return cereal.SlotInfoData(
                full_container_name=b.FullContainerName(
                    name=b.ContainerEnumName.COMBINED_HOTBAR_AND_INVENTORY_CONTAINER,
                    dynamic_id=None,
                ),
                slot=index, net_id_variant=int(item.net_id_variant or 0),
            )

        request_id = self._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[cereal.SwapActionData(
                source=slot_info(source_slot, source),
                destination=slot_info(destination_slot, destination),
            )],
            strings_to_filter=[],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )

        endpoints = frozenset(((None, source_slot), (None, destination_slot)))

        def require_new_swap_observations():
            self._unconfirmed_swap_slots.update(
                (None, index) for index, original in ((source_slot, source_observed),
                                                      (destination_slot, destination_observed))
                if _stack_snapshot(self._slots.get(index)) == _stack_snapshot(original)
            )

        def check_organization_swap():
            if not _checked_window():
                raise _InventoryMoveNotSubmitted("window_changed")
            own = self._pending_requests[request_id]
            if any(other is not own for other in self._requests_for_endpoints(endpoints)):
                raise _InventoryMoveNotSubmitted("a swap slot has an unsettled item-stack request")
            for index, original in ((source_slot, source), (destination_slot, destination)):
                if _stack_snapshot(self._known_main_transfer_slot(index)) != _stack_snapshot(original):
                    raise _InventoryMoveNotSubmitted("a swap slot changed before submission")

        def apply(response):
            success = response.result.name == "SUCCESS"
            if _checked_window is not None and success:
                for index, expected in ((source_slot, destination), (destination_slot, source)):
                    receipt = _exchange_receipt(response, _PLAYER_CONTAINERS, index)
                    if (receipt is None or receipt.amount != expected.stack_size
                            or (0 if receipt.item_stack_net_id is None else receipt.item_stack_net_id.raw_id)
                            != (expected.net_id_variant or 0)):
                        require_new_swap_observations()
                        return
            for container in response.containers or ():
                if container.full_container_name.name.name not in (
                    "HOTBAR_CONTAINER", "INVENTORY_CONTAINER",
                    "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER",
                ):
                    continue
                for slot in container.slots:
                    index = int(slot.slot)
                    if index not in (source_slot, destination_slot):
                        continue
                    if index == source_slot:
                        item = destination if success else source
                    elif index == destination_slot:
                        item = source if success else destination
                    else:
                        continue
                    # A newer InventorySlot/Content update may supersede the
                    # captured identity. A response has amounts/net IDs only.
                    original = (
                        source_observed if index == source_slot else destination_observed
                    )
                    current = self._slots.get(index)
                    if _checked_window is not None:
                        if _stack_snapshot(current) != _stack_snapshot(original):
                            continue
                    elif current is not original:
                        self._set_slot(index, _correct_observed_item(b, current, slot))
                        continue
                    self._set_slot(
                        index, None if int(slot.amount) > 0
                        and (item is None or int(item.id) == 0)
                        else _response_item(b, item, item, slot)
                    )
                    if _checked_window is not None and success:
                        self._unconfirmed_swap_slots.discard((None, index))
            if _on_confirmed is not None and success:
                _on_confirmed()

        return await self._request_item_stack(
            request, apply, timeout=timeout, queued=_queued,
            _endpoints=endpoints if _checked_window is not None else None,
            _at_write=_at_write if _checked_window is None else check_organization_swap,
            _exclusive_exchange=_checked_window is not None,
            _on_failed_submission=None if _checked_window is None else require_new_swap_observations,
        )

    async def _drop_cursor_item(self, window, *, whole_stack: bool, timeout: float, window_is_current):
        endpoints = frozenset(((id(window), 0),))
        if self._requests_for_endpoints(endpoints):
            raise RuntimeError("the cursor has an unsettled item-stack request")
        cursor = self._cursor_item
        if not _valid_transfer_stack(cursor):
            raise RuntimeError("dropping requires an observed cursor with a valid stack network ID")
        if not cursor.id:
            return None
        original = _stack_snapshot(cursor)
        amount = original.count if whole_stack else 1
        remaining = original.count - amount
        mode_generation = self._game_mode_generation()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        source = cereal.SlotInfoData(
            full_container_name=b.FullContainerName(name=b.ContainerEnumName.CURSOR_CONTAINER),
            slot=0, net_id_variant=original.net_id,
        )
        request_id = self._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[cereal.DropActionData(amount=amount, source=source, randomly=False)],
            strings_to_filter=[], strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )
        observed = False
        uncertain = False

        def at_write():
            if loop.time() >= deadline:
                raise TimeoutError
            if not window_is_current() or self._game_mode_generation() is not mode_generation:
                raise _InventoryMoveNotSubmitted("cursor drop window or game mode changed before submission")
            own = self._pending_requests[request_id]
            if any(pending is not own for pending in self._requests_for_endpoints(endpoints)):
                raise _InventoryMoveNotSubmitted("the cursor has an unsettled item-stack request")
            if _stack_snapshot(self._cursor_item) != original:
                raise _InventoryMoveNotSubmitted("cursor changed before drop submission")
            self._cursor_item = None

        def observe(_endpoint, _item):
            nonlocal observed
            observed = True

        def mark_uncertain():
            nonlocal uncertain
            uncertain = True
            self._retire_repeated_cursor(window, original)

        def apply(response):
            # Layout and mode authorize the write. The resulting drop belongs
            # to the cursor of the submitted window.
            if self._cursor_window is not window:
                return
            self._retire_repeated_cursor(window, original)
            if observed or uncertain or response.result.name != "SUCCESS":
                return
            if len(response.containers or ()) != 1:
                return
            receipt = _single_cursor_receipt(response)
            if (receipt is None or receipt.amount != remaining or receipt.durability_correction
                    or (remaining and int(receipt.item_stack_net_id.raw_id) != original.net_id)):
                return
            self._cursor_item = _response_item(b, cursor, cursor, receipt)

        return await self._request_item_stack(
            request, apply, timeout=max(0, deadline - loop.time()),
            _endpoints=endpoints, _at_write=at_write, _exclusive_exchange=True,
            _on_unconfirmed=mark_uncertain, _on_slot_observed=observe, _on_failed_submission=mark_uncertain,
        )

    async def drop_item(self, slot: int, amount: int = 1, *, timeout: float = 15, _queued: bool = False):
        """Drop part of an observed inventory stack; return the matching BDS verdict.

        Inventory state changes only through server response slots or later
        inventory packets. A successful reply is not proof of a visible drop.
        """
        if not 0 <= slot <= 255:
            raise ValueError("slot must fit in a byte")
        if not 1 <= amount <= 255:
            raise ValueError("amount must be between 1 and 255")
        source = self._slots.get(slot)
        if source is None or int(source.id) == 0:
            raise ValueError("slot has no observed item")
        source_origin = self._drop_origins.get(slot, source)

        b = self.packets.protocol.binding
        cereal = b.ItemStackRequestCereal
        request_id = self._allocate_request_id()
        request = b.ItemStackRequestPacketData.RequestData(
            client_request_id=b.ItemStackRequestId(raw_id=request_id),
            actions=[cereal.DropActionData(
                amount=amount,
                source=cereal.SlotInfoData(
                    full_container_name=b.FullContainerName(
                        name=b.ContainerEnumName.COMBINED_HOTBAR_AND_INVENTORY_CONTAINER,
                        dynamic_id=None,
                    ),
                    slot=slot, net_id_variant=int(source.net_id_variant or 0),
                ),
                randomly=False,
            )],
            strings_to_filter=[],
            strings_to_filter_origin=b.TextProcessingEventOrigin.UNKNOWN,
        )

        def apply(response):
            for container in response.containers or ():
                if container.full_container_name.name.name not in (
                    "HOTBAR_CONTAINER", "INVENTORY_CONTAINER",
                    "COMBINED_HOTBAR_AND_INVENTORY_CONTAINER",
                ):
                    continue
                for updated in container.slots:
                    if int(updated.slot) != slot:
                        continue
                    current = self._slots.get(slot)
                    # A prior drop can change the net ID without replacing the stack.
                    same_stack = current is not None and self._drop_origins.get(slot, current) is source_origin
                    item = (_response_item(b, current, current, updated) if same_stack
                            else _correct_observed_item(b, current, updated))
                    origin = source_origin if same_stack and int(item.id) != 0 else None
                    self._set_slot(slot, item, drop_origin=origin)

        return await self._request_item_stack(request, apply, timeout=timeout, queued=_queued)

    async def drop_selected_item(self, whole_stack: bool, containers) -> None:
        """Submit a world drop and maintain the client's drop-key prediction."""
        async with self._drop_key_lock:
            if containers.window is not None:
                raise RuntimeError("close the current window before using the drop key")
            await self._drop_hotbar_stack(whole_stack)

    async def _drop_hotbar_stack(self, whole_stack: bool) -> None:
        slot = self.selected_slot
        endpoints = ((None, slot),)
        if self._swap_slots_need_observation(endpoints) or self._has_submitted_request(endpoints, exclusive_only=True):
            raise _InventoryMoveNotSubmitted("unconfirmed drop slot needs a fresh server observation")
        observed = self._slots.get(slot)
        if observed is None:
            return
        source = self.item_or_empty(slot)
        if int(source.id) == 0 or int(source.stack_size) <= 0:
            return
        b = self.packets.protocol.binding
        count = int(source.stack_size)
        amount = count if whole_stack else 1
        empty = self._stack_at_count(None, 0)
        remaining = self._stack_at_count(source, count - amount)
        await self.packets.send(b.InventoryTransactionPacket(
            legacy_request_id=b.ItemStackLegacyRequestId(raw_id=0),
            legacy_set_item_slots=None,
            variant_transaction=b.NormalTransactionData(transaction=b.InventoryTransaction(actions=[
                b.InventoryAction(
                    source=b.InventorySource(type=b.InventorySourceType.WORLD_INTERACTION, container_id=None,
                                             flags=b.InventorySource.InventorySourceFlags.NO_FLAG),
                    slot=0, from_item_descriptor=empty,
                    to_item_descriptor=self._stack_at_count(source, amount),
                ),
                b.InventoryAction(
                    source=b.InventorySource(type=b.InventorySourceType.CONTAINER_INVENTORY,
                                             container_id=b.ContainerID.INVENTORY, flags=None),
                    slot=slot, from_item_descriptor=source,
                    to_item_descriptor=remaining,
                ),
            ])),
        ))
        # Accepted key drops may never produce an inventory-slot echo. A packet
        # received during submission already supersedes the local prediction.
        if self._slots.get(slot) is observed:
            self._drop_key_counts[slot] = count - amount
            if slot == self._selected_slot:
                self._notify_held_item()

    async def use_item(self, movement, *, before_send=None) -> None:
        """Submit one use-in-air transaction; server effects are observed separately."""
        x, y, z = await movement.wait_for_position_sync()
        b = self.packets.protocol.binding
        transaction = b.ItemUseInventoryTransaction(
            transaction=b.InventoryTransaction(actions=[]),
            action_type=b.ItemUseInventoryTransaction.ActionType.USE,
            trigger_type=b.ItemUseInventoryTransaction.TriggerType.PLAYER_INPUT,
            pos=b.BlockPos(x=0, y=0, z=0),
            face=255,
            slot=self.selected_slot,
            hand=b.HandSlot.MAINHAND,
            item=self.item_or_empty(self.selected_slot),
            from_pos=b.Vec3(x=x, y=y, z=z),
            click_pos=b.Vec3(x=0.0, y=0.0, z=0.0),
            target_block_id=0,
            client_predicted_result=b.ItemUseInventoryTransaction.PredictedResult.SUCCESS,
            client_cooldown_state=b.ItemUseInventoryTransaction.ClientCooldownState.OFF,
        )
        # Send item use in air as a standalone InventoryTransactionPacket.
        packet = b.InventoryTransactionPacket(
            legacy_request_id=b.ItemStackLegacyRequestId(raw_id=0),
            legacy_set_item_slots=None,
            variant_transaction=transaction,
        )
        if before_send is None:
            await self.packets.send(packet)
        else:
            await self.packets.send(packet, _before_send=before_send)

    def close(self):
        self._end_requests()
        self._qa_requests.clear()
        self._drop_origins.clear()
        if self._unsubscribe_reader_end is not None:
            self._unsubscribe_reader_end()
            self._unsubscribe_reader_end = None
        self._unsubscribe()

    async def _wait_for_request_sends(self):
        if self._request_sends:
            await asyncio.gather(*self._request_sends, return_exceptions=True)
