"""Bridge navigation to live inventory, block and container action owners."""

from __future__ import annotations

import asyncio
import math
from collections import Counter
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from bedrock_protocol import GameType

from ._route_contracts import EditControl, _NavigationEditResources
from .block_catalog import vanilla_blocks
from ._mining_speed import _mining_duration, _tool_speed
from .block_raycast import _UNIT_BOX, BlockRaycastResult
from .blocks import (
    BlockUpdate,
    MiningAborted,
    MiningFaceUnavailable,
)
from .inventory import (
    _MAIN_INVENTORY_SIZE,
    HeldItemStack,
    _InventoryMoveNotSubmitted,
    _stack_snapshot,
)
from .navigation import _DEFAULT_SUPPORT_BLOCKS, BlockPlacementGoal, NavigationEdit, NavigationRules
from ._navigation_goals import _block_placement_probe, _tower_top_probe
from .passages import _observed_empty_passage_hand, _PassageClickUnavailable
from .placement import (
    PlacementResult,
    observe_placement,
)

if TYPE_CHECKING:
    from .client import Client


@dataclass(frozen=True, slots=True)
class NavigationInteractions:
    """One binding per plan or action. Check the current session again before submission.

    Inventory owns request admission and selection, Blocks owns mining evidence,
    and Movement alone advances input. This adapter owns temporary windows and
    checks that the effect matches the route edit before it can be resumed.
    """

    bot: Client

    @property
    def passage_permission(self):
        return self.bot._navigation_passage_permission

    async def click_passage(self, hit, authorize, watch):
        inventory, containers, blocks = self.bot._live.inventory, self.bot._live.containers, self.bot._live.blocks
        if inventory is None or containers is None:
            return "unknown"
        selection = inventory.selected_slot, inventory.selection_revision

        def check():
            if self.passage_permission() is False:
                return "rejected"
            if (
                self.bot._live.inventory is not inventory
                or self.bot._live.containers is not containers
                or self.bot._live.blocks is not blocks
                or not blocks.mining.available
                or not _observed_empty_passage_hand(inventory, selection=selection)
            ):
                return "unknown"
            return "sent"

        def before_send():
            status = check()
            if status != "sent" or not authorize():
                raise _PassageClickUnavailable("unknown" if status == "sent" else status)

        if (status := check()) != "sent":
            return status
        assert hit.position is not None and hit.face is not None and hit.click_pos is not None
        await self.bot._live.movement.look_at(
            tuple(cell + offset for cell, offset in zip(hit.position, hit.click_pos, strict=True))
        )
        try:
            await containers.click_block(
                hit.position,
                blocks,
                face=hit.face,
                click_pos=hit.click_pos,
                _before_send=before_send,
                _passage_owner=watch,
            )
        except _PassageClickUnavailable as error:
            return "rejected" if error.args == ("rejected",) else "unknown"
        return "sent"

    def _edits_supported(self):
        return (
            self.bot._ordinary_survival_actions_supported()
            and self.bot.game_mode == GameType.SURVIVAL
            and self.bot._live.inventory is not None
        )

    def _carried_slots(self, owned_request=None):
        inventory = self.bot._live.inventory
        if inventory is None or inventory._request_stream_ended:
            return {}
        slots = {
            slot: item
            for slot in range(_MAIN_INVENTORY_SIZE)
            if (item := inventory._confirmed_action_slot(slot, owned_request)) is not None
        }
        if (
            self.bot._live.containers is not None
            and not self.bot._live.containers._window_close_requested
            and any(slot < 9 for slot in slots)
        ):
            return slots
        return {slot: item for slot, item in slots.items() if slot < 9}

    def _dig_tool(self, rule, slots, registry):
        """Rank real carried slots, including confirmed empty hands, for this break."""
        selected = self.bot._live.inventory.selected_slot
        winner, best = None, None
        efficiency = int(self.bot.protocol.binding.Enchant.Type.EFFICIENCY)
        for index, item in slots.items():
            name = registry.name_for_id(item.id) if registry is not None and item.id else None
            if rule.required is not None and name not in rule.required:
                continue
            speed = 1.0
            if name is not None:
                speed = _tool_speed(rule, name, item, efficiency)
            rank = speed, index == selected, -index
            if best is None or rank > best:
                winner, best = index, rank
        return winner, None if best is None else best[0]

    def resources(self, rules: NavigationRules, owned_request):
        if not self._edits_supported():
            return _NavigationEditResources()
        slots = self._carried_slots(owned_request)
        registry = self.bot.item_registry
        mine_denied = self.bot._navigation_edit_permission_denied("dig")
        build_denied = self.bot._navigation_edit_permission_denied("place")
        # A confirmed transfer can change a stack's slot or network ID without changing its contents.
        stacks = Counter(replace(_stack_snapshot(item), net_id=None) for item in slots.values())
        resource_snapshot = (registry, stacks)

        protected = (
            rules._resolve_dimensions(self.bot._live.blocks.dimension_id).protected_digs if rules.protected_digs else ()
        )

        # Cache ranking by material within this inventory snapshot. Terrain
        # identity and protection still have to be checked for every position.
        options = {}

        def dig_option(position):
            blocks = self.bot._live.blocks
            target = None if blocks is None else blocks._navigation_dig_rule(position, require_dry=False)
            if target is None:
                return None, None
            state, parts = target
            if any(part.position in protected for part in parts):
                return None, None
            runtime_id = parts[0].runtime_id
            if runtime_id not in options:
                slot, speed = self._dig_tool(state.mining_rule, slots, registry)
                ticks = None
                if speed and registry is not None and rules.costs.dig_tick:
                    known = vanilla_blocks(blocks._protocol).get(state.name)
                    if known is not None and math.isfinite(known.hardness) and known.hardness >= 0:
                        ticks = max(1, math.ceil(_mining_duration(known.hardness, speed, True)))
                options[runtime_id] = slot, ticks
            return options[runtime_id]

        def can_dig(position):
            return dig_option(position)[0] is not None

        def dig_ticks(position):
            return dig_option(position)[1]

        digs = can_dig if rules.max_digs != 0 and rules.dig_blocks != () and slots else None
        materials = ()
        if rules.max_placements != 0 and registry is not None and self.bot._live.containers is not None:
            counts = Counter()
            for item in slots.values():
                name = registry.name_for_id(item.id) if item.id and item.stack_size > 0 else None
                if name is not None:
                    counts[name] += item.stack_size
            names = rules.support_blocks
            if names is None:
                names = (*_DEFAULT_SUPPORT_BLOCKS, *sorted(counts.keys() - set(_DEFAULT_SUPPORT_BLOCKS)))
            materials = tuple((name, counts[name]) for name in names if counts[name])
        return _NavigationEditResources(
            can_dig=digs,
            dig_ticks=dig_ticks if digs else None,
            snapshot=resource_snapshot,
            mine_denied=mine_denied,
            build_denied=build_denied,
            placement_materials=materials,
        )

    async def _transfer_item(self, inventory, source, destination, slots, admit, time_left):
        containers = self.bot._live.containers
        if containers is None:
            return "unreachable"
        source_before, destination_before = (_stack_snapshot(slots[index]) for index in (source, destination))
        endpoints = frozenset(((None, source), (None, destination)))
        owned_window = None
        confirmed_item = None
        moving_to_empty = destination_before.item_id == 0

        def remember_window(window):
            nonlocal owned_window
            owned_window = window

        def require_transfer_slots():
            if (
                not admit(None)
                or _stack_snapshot(inventory._confirmed_action_slot(source)) != source_before
                or _stack_snapshot(inventory._confirmed_action_slot(destination)) != destination_before
            ):
                raise _InventoryMoveNotSubmitted("navigation inventory changed before transfer")

        def confirm_swap():
            nonlocal confirmed_item
            confirmed_item = source_before

        def confirm_move(amount):
            nonlocal confirmed_item
            item = inventory._observed_stack(destination)
            if (
                amount == source_before.count
                and item is not None
                and item == replace(source_before, net_id=item.net_id)
            ):
                confirmed_item = item

        failure = rejection = None
        try:
            window = containers.window
            if window is None:
                window = await containers.open_inventory_screen(
                    timeout=time_left(),
                    _on_observed=remember_window,
                    _before_send=require_transfer_slots,
                )
            require_transfer_slots()

            transfer_started = False

            def window_current():
                return containers.window is window and not containers._window_close_requested

            def check_submission():
                nonlocal transfer_started
                if not window_current():
                    return False
                # The checked transfer registers its request before calling this guard.
                pending = inventory._requests_for_endpoints(endpoints)
                if len(pending) != 1 or pending[0].endpoints != endpoints or pending[0].submitted:
                    return False
                (own,) = pending
                transfer_started = (
                    _stack_snapshot(inventory._confirmed_action_slot(source, own)) == source_before
                    and _stack_snapshot(inventory._confirmed_action_slot(destination, own)) == destination_before
                    and admit(own, submitting=True)
                )
                return transfer_started

            if moving_to_empty:

                def move_window_current():
                    if not transfer_started:
                        return check_submission()
                    # Both endpoints are player slots, so the matching verdict
                    # can still settle them after navigation closes its window.
                    return self.bot._live.inventory is inventory and not inventory._request_stream_ended

                reply = await inventory.move_item(
                    source,
                    destination,
                    source_before.count,
                    timeout=time_left(),
                    _expected_slots=(source_before, destination_before),
                    _window_is_current=move_window_current,
                    _on_range_confirmed=confirm_move,
                )
            else:
                reply = await inventory.swap_items(
                    source,
                    destination,
                    timeout=time_left(),
                    _checked_window=check_submission,
                    _on_confirmed=confirm_swap,
                )
            if reply is None:
                return "unknown"
            if reply.result.name != "SUCCESS":
                operation = "move" if moving_to_empty else "swap"
                rejection = ("rejected", f"inventory_{operation}:{reply.result.name}")
                return rejection
            if (
                confirmed_item is None
                or _stack_snapshot(inventory._confirmed_action_slot(source)) != destination_before
                or _stack_snapshot(inventory._confirmed_action_slot(destination)) != confirmed_item
            ):
                return "unknown"
        except BaseException as error:
            failure = error
            raise
        finally:
            if owned_window is not None and owned_window is containers.window:
                try:
                    # An owned window still needs a close request when the transfer wait was interrupted.
                    remaining = time_left()
                    cleanup_time = min(remaining, 1) if remaining > 0 else 1
                    async with asyncio.timeout(cleanup_time):
                        await containers.close_window(timeout=cleanup_time, _expected_window=owned_window)
                except Exception as error:
                    if failure is None and rejection is None:
                        raise
                    if failure is not None:
                        failure.add_note(f"navigation inventory close failed: {error!r}")
        return confirmed_item

    async def apply_edit(self, edit: NavigationEdit, control: EditControl):
        return await _EditInteraction(self, edit, control).execute()


class _EditInteraction:
    """Inventory and hit evidence for one requested edit on this session."""

    def __init__(self, service: NavigationInteractions, edit: NavigationEdit, control: EditControl):
        self.service, self.edit, self.control = service, edit, control
        self.bot = service.bot
        self.submitted = False

    async def execute(self):
        self.blocks, self.movement, self.inventory, self.creative = (
            self.bot._live.blocks,
            self.bot._live.movement,
            self.bot._live.inventory,
            self.bot._live.creative,
        )
        if (
            self.blocks is None
            or self.movement is None
            or self.inventory is None
            or self.creative is None
            or not self.control.valid_stance()
            or not self.service._edits_supported()
        ):
            return "unreachable"
        if self.bot._navigation_edit_permission_denied(self.edit.kind):
            self.control.validate_edit(None)
            return "unreachable"
        self.registry = self.bot.item_registry
        self.generation = self.creative._game_mode_generation
        self.slots = self.service._carried_slots()
        self.loop = asyncio.get_running_loop()

        self.dig = self.edit.kind == "dig"
        self.tower = self.edit._tower_landing
        self.dig_target = self.blocks._navigation_dig_rule(self.edit.position) if self.dig else None
        if self.dig and (self.dig_target is None or self.dig_target[0].name != self.edit.block_name):
            self.control.validate_edit(None)
            return "unknown"
        if not self.dig and self.blocks._navigation_support_state(self.edit.block_name) is None:
            self.control.validate_edit(None)
            return "unknown"
        self.placement_goal = None if self.dig else BlockPlacementGoal(self.edit.position)
        dig_parts = () if self.dig_target is None else self.dig_target[1]
        self.paired_break = dig_parts if len(dig_parts) > 1 else ()
        self.dig_outline = self.blocks._navigation_door_outline_at if self.paired_break else None

        self.selected = self.inventory.selected_slot
        if self.dig:
            self.slot, _ = self.service._dig_tool(self.dig_target[0].mining_rule, self.slots, self.registry)
        else:
            self.slot = min((index for index, item in self.slots.items() if self.eligible(item)),
                            key=lambda index: (index != self.selected, index), default=None)
        if self.slot is None:
            return "unreachable"
        self.item = self.slots[self.slot]
        self.before = _stack_snapshot(self.item)
        self.selection = self.inventory.selection_revision

        try:
            if not self.admit(None):
                return "unknown"
            rejected = await self.equip()
            if rejected is not None:
                return rejected
            if not self.held():
                return "unknown"
            return await self.mine() if self.dig else await self.place()
        except (MiningAborted, MiningFaceUnavailable, TimeoutError, ConnectionError, _InventoryMoveNotSubmitted):
            return "unknown"
        except Exception:
            if self.submitted:
                return "unknown"
            raise

    def time_left(self):
        return max(0, self.control.deadline - self.loop.time())


    def click_ray(self):
        if self.dig:
            return self.blocks._sample_mining_face(self.edit.position, encoded=True, outline_at=self.dig_outline)
        probe = (
            _tower_top_probe(self.blocks, self.edit.stance)
            if self.tower is not None
            else _block_placement_probe(self.placement_goal, self.blocks)
        )
        return BlockRaycastResult("miss", self.blocks.dimension_id) if probe is None else probe(self.movement.input_position)


    def eligible(self, item):
        name = None if self.registry is None else self.registry.name_for_id(item.id)
        if not self.dig:
            return name == self.edit.block_name and item.stack_size > 0
        required = self.dig_target[0].mining_rule.required
        return required is None or name in required


    def current_edit(self, owned_request=None):
        if (
            not self.control.valid_stance()
            or self.bot._live.blocks is not self.blocks
            or self.bot._live.inventory is not self.inventory
            or self.bot._live.creative is not self.creative
            or self.creative._game_mode_generation is not self.generation
            or not self.service._edits_supported()
            or self.bot.item_registry is not self.registry
        ):
            return False
        if self.bot._navigation_edit_permission_denied(self.edit.kind):
            if not self.submitted:
                self.control.validate_edit(owned_request)
            return False
        return True

    def admit(self, owned_request, *, submitting=False):
        if not self.current_edit(owned_request) or not self.blocks.mining.available or self.inventory.selection_revision != self.selection:
            return False
        # Validate the click geometry before changing the hand or either slot.
        if submitting:
            return self.click_ray().status == "hit" and self.control.mark_submitted(owned_request)
        return self.control.validate_edit(owned_request) and self.click_ray().status == "hit"

    def preconditions(self):
        return self.current_edit() and _stack_snapshot(self.inventory._confirmed_action_slot(self.slot)) == self.before

    def held(self):
        return self.preconditions() and self.inventory.selection_revision == self.selection and self.inventory.selected_slot == self.slot

    def mark(self):
        self.submitted = self.control.mark_submitted(None)
        return self.submitted

    def verify_selection(self):
        if not self.preconditions() or not self.admit(None):
            raise MiningFaceUnavailable("target_changed")

    async def equip(self):
        transferred = self.slot >= 9
        if transferred:
            destination = min(
                (index for index in self.slots if index < 9 and self.slots[index].net_id_variant != self.item.net_id_variant),
                key=lambda index: (bool(self.slots[index].id), index != self.selected, index),
                default=None,
            )
            if destination is None:
                return "unreachable"
            try:
                result = await self.service._transfer_item(
                    self.inventory,
                    self.slot,
                    destination,
                    self.slots,
                    self.admit,
                    self.time_left,
                )
            except OSError:
                # A transport failure can leave the inventory request awaiting its verdict.
                return "unknown"
            if not isinstance(result, HeldItemStack):
                return result
            self.slot = destination
            self.item = self.inventory._confirmed_action_slot(self.slot)
            if _stack_snapshot(self.item) != result:
                return "unknown"
            self.before = result
        if self.slot != self.selected or transferred:
            if not await self.control.refresh_edit():
                return "unknown"
            await self.inventory.announce_equipment(self.slot, self.item, _before_send=self.verify_selection)
            expected_selection = self.selection + int(self.slot != self.selected)
            if self.inventory.selection_revision != expected_selection:
                return "unknown"
            self.selection = expected_selection

    async def mine(self):
        if not await self.control.refresh_edit():
            return "unknown"

        def check_start():
            if self.held():
                if self.blocks._navigation_dig_rule(self.edit.position) != self.dig_target:
                    self.control.validate_edit(None)
                elif self.mark():
                    return
            raise MiningFaceUnavailable("target_changed")

        def accept_air(update):
            state = self.blocks._vanilla_state(update.runtime_id)
            return state is not None and state.is_air

        def check_mining():
            current_item = self.inventory._confirmed_action_slot(self.slot)
            if (
                not self.current_edit()
                or not self.blocks._navigation_dig_still_safe(self.dig_target)
                or self.inventory.selection_revision != self.selection
                or self.inventory.selected_slot != self.slot
                or current_item is None
                or not self.eligible(current_item)
            ):
                raise MiningFaceUnavailable("target_changed")

        async def advance_mining():
            check_mining()
            return await self.control.advance(check_mining=check_mining)

        try:
            await self.blocks.mining.mine_block(
                self.edit.position,
                face=None,
                timeout=self.time_left(),
                before_start=check_start,
                _accept_update=accept_air,
                _send_actions=self.control.send_actions,
                _advance=advance_mining,
                _outline_at=self.dig_outline,
                _paired_break=self.paired_break,
            )
        except (Exception, asyncio.CancelledError) as error:
            receipt = getattr(error, "break_receipt", None)
            if (
                not isinstance(receipt, BlockUpdate)
                or receipt.position != self.edit.position
                or receipt.layer != 0
                or not accept_air(receipt)
            ):
                receipt = None
            if receipt is not None:
                self.control.record_confirmed_effect()
            if getattr(error, "mining_release_unconfirmed", False) is True:
                self.control.record_mining_release(receipt)
            elif self.submitted and receipt is None:
                # A released control says nothing about the server-side effect.
                # Keep the outstanding receipt and explain why observation ended.
                if isinstance(error, TimeoutError):
                    return "unknown", "mining_timeout"
                if isinstance(error, MiningFaceUnavailable):
                    return "unknown", "mining_conditions_changed"
            raise
        self.control.record_confirmed_effect()
        return "confirmed" if self.blocks._navigation_dig_complete(self.dig_target) else "unknown"

    def record_placement_effect(self, result):
        if (isinstance(result, PlacementResult) and result.submitted is True
                and result.target == self.edit.position and result.world_change is not None
                and result.inventory_change is not None):
            self.control.record_confirmed_effect()

    async def place(self):
        if self.bot._live.containers is None:
            return "unreachable"
        if self.tower is not None:
            hit = self.click_ray()
            if hit.status != "hit" or not await self.control.refresh_edit():
                return "unknown"
            await self.movement.look_at(
                tuple(cell + local for cell, local in zip(hit.position, hit.click_pos, strict=True))
            )
            for i in range(4):
                await self.control.advance(takeoff=self.held if i == 0 else None)
            if not self.movement._tower_above_placement(self.tower):
                return "unknown"
        eye = self.movement.input_position
        hit = self.click_ray()
        if hit.status != "hit":
            return "unknown" if hit.status == "unknown" else "unreachable"
        assert hit.position is not None and hit.face is not None and hit.click_pos is not None
        await self.movement.look_at(tuple(cell + local for cell, local in zip(hit.position, hit.click_pos, strict=True)))
        if self.tower is None and not await self.control.refresh_edit():
            return "unknown"

        def validate_click():
            if not self.held() or not self.blocks.mining.available or self.movement.input_position != eye or self.click_ray() != hit:
                return False
            return self.mark()

        try:
            result = await observe_placement(
                self.bot._live.containers,
                self.blocks,
                self.creative,
                hit.position,
                face=hit.face,
                click_pos=hit.click_pos,
                expected_block_name=self.edit.block_name,
                timeout=self.time_left(),
                _validate_click=validate_click,
                _advance=self.control.advance,
            )
        except asyncio.CancelledError as error:
            self.record_placement_effect(getattr(error, "placement_progress", None))
            raise
        self.record_placement_effect(result)
        if result.reason == "observations_complete":
            state = self.blocks.ordinary_block_state(self.edit.position)
            if (
                state is not None
                and state.name == self.edit.block_name
                and self.blocks._stance_support(self.edit.position) is True
                and self.blocks.observed_block_collision_boxes(self.edit.position) == (_UNIT_BOX,)
                and self.blocks.air(self.edit.position, layer=1) is True
            ):
                if self.tower is not None:
                    while self.movement._motion.jump.floor is not None:
                        await self.control.advance()
                    await self.control.advance()
                    await self.control.advance()
                self.bot._notify_placement_completion(
                    result, self.bot._placement_completion_observers, "placement completion observer failed"
                )
                return "confirmed"
        return "unknown" if self.submitted else "unreachable"
