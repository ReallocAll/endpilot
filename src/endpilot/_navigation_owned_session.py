"""A single dry action on the original session's existing typed input lane."""

import asyncio
from asyncio import sleep
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from math import isfinite
from time import perf_counter_ns

from bedrock_protocol import DecodeError

from ._movement_wire import InputReceipt
from ._navigation_terrain import Cell, _dry_primary, _dry_states
from ._navigation_dry_action import DryActionPlan, dry_opening_cell
from ._navigation_dry_sequence import DryWaypointPlan
from ._navigation_program import DryProgram
from ._navigation_frontier import initial_frontier
from ._navigation_motion import DryFrame, NoDryMotion, _MAX_PROGRAM_FRAMES, forward_tail
from ._navigation_opening import OpeningCapture
from ._navigation_plan import NoDryRoute
from ._navigation_predicted_place import LevelPlacementOrigin, plain_placement_state
from ._navigation_dry_terrain import DryTerrain
from ._navigation_sections import SectionQuery, _xyz
from .block_data import vanilla_block_state
from .blocks import Blocks
from .client_clock import TICK_PERIOD_NS, _skip_expired_input_slots
from .navigation import FootGoal, NearXZGoal, NavigationObservation, NavigationResult, NavigationStart, XZGoal
from .placement import _PlacementInputStopped, observe_placement
from .protocol import RawPacket


# Calibrated candidate, not an observed rest or arrival guarantee.
_DYNAMIC_SETTLE_NS = 4 * TICK_PERIOD_NS
# Keep the predicted action adjacent to the original stream. After the one
# follow-up frame, wait for receipts only, not more synthetic rest frames.
_PREDICTED_PLACE_NS = 6 * TICK_PERIOD_NS
_PLACEMENT_RECEIPT_SECONDS = 1.


_navigation_context = ContextVar("owned_navigation_context", default=None)


class DryJoinCapture:
    """Original JOIN evidence, before any startup packet replay."""

    def __init__(self, packets):
        self.opening = OpeningCapture(packets)
        self.terrain = DryTerrain(packets.protocol)

    def original(self, raw):
        self.opening.original(raw)
        self.terrain.observe(raw)


class _UncertainNavigationWrite(Exception):
    """The link was entered without a definite completed write."""


class _ExpiredNavigationSlot(Exception):
    """An input's selected clock slot expired before the link was entered."""


@dataclass(slots=True)
class _LinkWrite:
    """One exact encoded write authorized on the original PLAY connection."""

    packet: object
    raw: RawPacket
    slot: tuple[int, int, int] | None = None
    before_click: Callable[[], None] | None = None
    sender: asyncio.Task = field(default_factory=asyncio.current_task)
    entered: bool = False

    def validate(self, packet, raw):
        if (self.entered or packet is not self.packet or raw != self.raw
                or asyncio.current_task() is not self.sender):
            raise PermissionError("unregistered owned navigation write")

    def require_slot(self, clock):
        if self.slot is None:
            raise PermissionError("input lacks a reserved slot")
        tick, deadline_ns, earliest_ns = self.slot
        now = perf_counter_ns()
        if (clock.get_tick() != tick or clock.deadline_ns != deadline_ns or now < earliest_ns
                or _skip_expired_input_slots(deadline_ns, now) != deadline_ns):
            raise _ExpiredNavigationSlot


@dataclass(slots=True)
class _PlacementLane:
    origin: LevelPlacementOrigin
    target: Cell
    neutral: DryFrame
    expected_id: int | None
    expected_name: str | None
    deadline_ns: int
    selection_current: Callable[[], bool]
    blocks: Blocks
    click_entered: bool = False
    click_definite: bool = False
    followup: InputReceipt = field(default_factory=InputReceipt)

    def expects(self, runtime_id):
        if not plain_placement_state(runtime_id):
            return False
        if self.expected_id is not None:
            return runtime_id == self.expected_id
        return vanilla_block_state(runtime_id, hashed=True).name == self.expected_name


class OwnedDrySession:
    """One selected test action, never a reusable standing pose or a fallback."""

    def __init__(self, session, capture: DryJoinCapture, movement):
        self.session = session
        self.movement = movement
        movement._owned_dry = self
        self.packets = session.packets
        self.protocol = self.packets.protocol
        self.opening = capture.opening.finish()
        self.controls = capture.opening.controls
        self.terrain = capture.terrain
        self.owner = movement._input_owner
        self.packets._install_owned_navigation_guard(
            self.owner, self._before_link, on_link_failure=self._ordinary_link_failed)
        b = self.protocol.binding
        self._position_writes = frozenset(kind.ID for kind in (
            b.InventoryTransactionPacket, b.InteractPacket, b.PlayerActionPacket,
            b.MovePlayerPacket, b.RequestAbilityPacket,
        ))
        self._life_events = frozenset(kind.ID for kind in (
            b.ChangeDimensionPacket,b.DisconnectPacket,b.DeathInfoPacket,b.StartGamePacket))
        self._correction_events = (b.CorrectPlayerMovePredictionPacket.ID,b.packet_id("ServerPlayerPostMovePositionPacket"))
        self._pose_events = frozenset(kind.ID for kind in (
            b.RespawnPacket,b.MovePlayerPacket,b.MoveActorAbsolutePacket,b.MoveActorDeltaPacket,
            b.SetActorMotionPacket,b.SetPlayerGameTypePacket,b.UpdatePlayerGameTypePacket,
            b.SetHealthPacket,b.RemoveActorPacket,b.SetActorLinkPacket,b.PlayStatusPacket))
        self._edit_events = frozenset(kind.ID for kind in (
            b.UpdateBlockPacket,b.UpdateBlockSyncedPacket,b.UpdateSubChunkBlocksPacket,
            b.BlockActorDataPacket,b.BlockEventPacket))
        self._resume_cut = None
        self._resume_pose = None
        self._resume_unsubscribe = None
        self._ordinary = False
        self.program = DryProgram(self.opening, self.terrain, self._current)
        self._last_clock_tick = None
        self.program.next_input_ns = self.movement._last_input_ns + TICK_PERIOD_NS
        self._prediction = None
        self._placement = None
        self.reader = None
        self._changed = asyncio.Event()
        self._invalidated = asyncio.Event()
        self._action_done = asyncio.Event()
        self._action_done.set()
        self._reason = None
        self._plan_failure = None
        self._used = False
        self._retired = False
        self._task = None
        self._writing: _LinkWrite | None = None
        self._unsubscribe = (
            self.packets.subscribe_raw(self._observe),
            self.packets.subscribe_reader_end(lambda _: self._invalidate("play_reader_ended")),
        )

    def bind_reader(self, reader):
        if self.reader is not None or reader is not self.packets._reader_task:
            raise RuntimeError("owned navigation needs the original PLAY reader")
        self.reader = reader

    def _invalidate(self, reason):
        if self._reason is None:
            self._reason = reason
        self._changed.set()
        self._invalidated.set()

    async def stop(self, *, wait: bool = True) -> bool:
        if self._task is None:
            return False
        self._invalidate("navigation_stopped")
        # A transport callback may await a child task carrying the original
        # navigation context. Neither can wait for its own send to finish.
        if (not wait or asyncio.current_task() in (self._task, self.reader)
                or _navigation_context.get() is self):
            return True
        await self._action_done.wait()
        return True

    async def _interruptible_wait(self, coroutine, *, release_on_abort=None):
        operation = asyncio.create_task(coroutine)
        invalidated = asyncio.create_task(self._invalidated.wait())
        try:
            try:
                await asyncio.wait((operation, invalidated), return_when=asyncio.FIRST_COMPLETED)
                if not operation.done() or operation.cancelled():
                    raise PermissionError("owned navigation authority lost")
                result = operation.result()
            finally:
                for task in (operation, invalidated):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(operation, invalidated, return_exceptions=True)
        except BaseException:
            if release_on_abort is not None:
                def release_if_acquired(task):
                    if not task.cancelled() and task.exception() is None and task.result():
                        release_on_abort()
                if operation.done():
                    release_if_acquired(operation)
                else:
                    operation.add_done_callback(release_if_acquired)
            raise
        return result

    def close(self):
        self._invalidate("navigation_life_changed")
        self._retire()
        self.withdraw_ordinary_input()

    def _retire(self):
        if self._retired:
            return
        self._retired = True
        self.terrain.retire()
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        terminal = self.program.terminal
        if (self._reason == "effect_unobserved" and terminal is not None
                and terminal.neutral
                and self._same_original_life()):
            self._resume_cut = (self.movement._tick - 1, self.packets._ingress_epoch)
            # Movement is already observing PLAY, so its position is applied
            # before this subscriber can pin the current original report.
            self._resume_unsubscribe = self.packets.subscribe_raw(self._observe_resume)

    def _same_original_life(self):
        return (self.opening is not None and self.opening.packets is self.packets
                and self.opening.player_uuid == self.session.player_uuid
                and self.opening.runtime_id == self.session.player_id
                and self.opening.unique_id == self.session.player_unique_id
                and self.reader is not None and self.reader is self.packets._reader_task
                and not self.reader.done() and self.packets._input_owner is self.owner
                and self.session._end_state.result is None and self.session.dimension_id == 0
                and self.session._dimensions.active is None and not self.movement._respawn_pending)

    def withdraw_ordinary_input(self):
        self._ordinary = False
        self._prediction = None
        self._resume_cut = self._resume_pose = None
        stop, self._resume_unsubscribe = self._resume_unsubscribe, None
        if stop is not None:
            stop()

    def _ordinary_link_failed(self, kind):
        b = self.protocol.binding
        if (self._ordinary or self._placement is not None) and kind in self._position_writes | {b.PlayerAuthInputPacket.ID}:
            self.withdraw_ordinary_input()

    def navigation_start(self) -> NavigationStart | None:
        if self._used or not self._current():
            return None
        try:
            cell = dry_opening_cell(self.opening.ready, self.opening.look)
        except ValueError:
            return None
        return NavigationStart(cell)

    def navigation_observation(self) -> NavigationObservation | None:
        # Read the original, unconsumed resume proof without acquiring input
        # authority or changing its facing, position, or lifetime.
        if (not self._retired or self._reason != "effect_unobserved" or self._ordinary
                or self._resume_cut is None or self._resume_pose is None or self._placement is not None
                or not self._same_original_life() or not self.packets._navigation_boundary_clear()
                or not self.controls.current() or self.terrain.invalid
                or not self.terrain.available()):
            return None
        tick, _ = self._resume_cut
        observation, _ = self._resume_pose
        if (tick != self.movement._tick - 1 or observation.source != "MovePlayer"
                or self.movement.position_observation is not observation
                or self.movement.input_position != observation.position):
            return None
        return NavigationObservation(observation.position, observation.sequence, tick)

    def allows_ordinary_input(self):
        if self._ordinary:
            if self._same_original_life():
                return True
            self.withdraw_ordinary_input()
            return False
        if (self._placement is not None or self._resume_pose is None
                or not self.packets._navigation_boundary_clear()):
            return False
        observation, rotation = self._resume_pose
        if (not self._same_original_life() or self.movement.position_observation is not observation
                or self.movement.input_position != observation.position):
            self.withdraw_ordinary_input()
            return False
        self._resume_cut = self._resume_pose = self._prediction = None
        self.movement._set_facing(*rotation)
        self._ordinary = True
        return True

    def _observe_resume(self, raw):
        try:
            self._observe_resume_pose(raw)
        except Exception:
            self.withdraw_ordinary_input()
            raise

    def _canonical_observation(self, raw):
        packet=self.protocol.decode(raw)
        if raw.header != raw.packet_id or self.protocol.encode(packet) != raw:
            raise ValueError("noncanonical navigation observation")
        return packet

    def _observe_context(self, raw, *, resumed=False):
        self.controls.observe(raw,self.opening.runtime_id,self.opening.unique_id)
        if self.controls.invalid or resumed and not self.controls.current():
            return "navigation_controls_changed"
        return self.terrain.publication_error(raw)

    def _pose_change(self, kind, packet, *, resumed=False):
        """Original actor scope is common; the resume handshake is stricter."""
        b=self.protocol.binding
        runtime,unique=self.opening.runtime_id,self.opening.unique_id
        if kind in (b.SetPlayerGameTypePacket.ID,b.UpdatePlayerGameTypePacket.ID):
            if ((kind==b.SetPlayerGameTypePacket.ID or packet.target_player==unique)
                    and (resumed or packet.player_game_type.name!="SURVIVAL")):
                return "navigation_controls_changed"
        elif (kind==b.RespawnPacket.ID and packet.runtime_id in (0,runtime)
                or kind==b.SetHealthPacket.ID and packet.health<=0
                or kind==b.RemoveActorPacket.ID and packet.entity_id==unique
                or kind==b.PlayStatusPacket.ID and int(packet.status)==3):
            return "navigation_life_changed"
        elif (kind==b.MovePlayerPacket.ID and packet.player_id in ((runtime,) if resumed else (0,runtime))
                or kind in (b.MoveActorAbsolutePacket.ID,b.MoveActorDeltaPacket.ID) and packet.move_data.runtime_id in (0,runtime)
                or kind==b.SetActorMotionPacket.ID and packet.runtime_id in (0,runtime) and any(_xyz(packet.motion))
                or kind==b.SetActorLinkPacket.ID and unique in (packet.link.a,packet.link.b)):
            return "navigation_pose_changed"
        return None

    def _observe_resume_pose(self, raw):
        epoch = self.packets._original_ingress(raw)
        if epoch is None:
            return
        b = self.protocol.binding
        kind = raw.packet_id
        if self._ordinary:
            if (not self._same_original_life() or kind in self._life_events or kind == b.RespawnPacket.ID
                    or kind == b.RemoveActorPacket.ID
                    and self.protocol.decode(raw).entity_id == self.opening.unique_id
                    or kind == b.SetHealthPacket.ID and self.protocol.decode(raw).health <= 0):
                self.withdraw_ordinary_input()
            return
        if self._resume_cut is None:
            return
        tick, after = self._resume_cut
        if epoch <= after:
            return
        if (not self._same_original_life() or kind in self._life_events or kind in self._correction_events
                or kind in (b.RespawnPacket.ID,b.SetActorLinkPacket.ID)
                or self._observe_context(raw,resumed=True) is not None):
            self.withdraw_ordinary_input()
            return
        if kind == b.SubChunkPacket.ID:
            try:
                packet=self._canonical_observation(raw)
                if int(packet.dimension_type)==0 and self.terrain.matching_reads(packet,epoch):
                    self.withdraw_ordinary_input()
            except (DecodeError,TypeError,ValueError):
                self.withdraw_ordinary_input()
            return
        if kind in self._edit_events:
            try:
                packet=self._canonical_observation(raw)
            except (DecodeError,TypeError,ValueError):
                self.withdraw_ordinary_input()
                return
            place = self._placement
            for pos in self.terrain.edited_cells(packet):
                if (place is not None and place.click_entered and pos == place.target
                        and type(packet) is b.UpdateBlockPacket and int(packet.layer) == 0
                        and place.expects(packet.runtime_id)):
                    # The one admitted inert cube is outside the protected
                    # body; its actual primary-layer receipt is not floor drift.
                    continue
                if self.terrain.watches(pos) or place is not None and pos in place.origin.rows:
                    if not self._same_placement_row(place, packet, pos):
                        self.withdraw_ordinary_input()
                        break
                if self._prediction is not None and pos in self._prediction.rows:
                    self._prediction = None
            return
        if kind not in self._pose_events:
            return
        try:
            packet=self._canonical_observation(raw)
            if kind==b.MovePlayerPacket.ID and packet.player_id==self.opening.runtime_id:
                position = _xyz(packet.pos)
                rotation = packet.rot.x, packet.rot.y
                observation = self.movement.position_observation
                if (self._placement is None and packet.tick == tick and int(packet.reset_position) == 0 and packet.on_ground
                        and not packet.riding_id and all(map(isfinite, position + rotation))
                        and observation is not None and observation.source == "MovePlayer"
                        and observation.position == position):
                    self._resume_pose = observation, rotation
                    return
            if self._pose_change(kind,packet,resumed=True) is None:
                return
        except (DecodeError,TypeError,ValueError):
            pass
        self.withdraw_ordinary_input()

    def has_predicted_placement(self):
        return self._placement is not None or (
            self._prediction is not None and not self.allows_ordinary_input())

    def _placement_current(self, place):
        return (place is not None and self._placement is place and self._resume_cut is not None
                and self._same_original_life() and self.controls.current()
                and self.movement._action_lock.locked() and place.selection_current()
                and self.terrain.available())

    def _same_placement_row(self, place, packet, pos):
        # Stock can re-announce neighboring values with the placement
        # receipt. This exception is for receipt collection *after* the
        # final write only; it can never authorize any further input.
        if (place is None or not place.click_definite or not place.followup.confirmed
                or not self._placement_current(place) or pos == place.target
                or type(packet) is not self.protocol.binding.UpdateBlockPacket or int(packet.layer) != 0):
            return False
        row = place.origin.rows.get(pos)
        runtime = packet.runtime_id
        if (row is None or _dry_primary(row, _dry_states()) != runtime
                or vanilla_block_state(runtime, hashed=True) is None
                or place.blocks._closed or place.blocks.dimension_id != 0):
            return False
        main = place.blocks.observed_block(pos)
        secondary = place.blocks.observed_block(pos, layer=1)
        return (main is not None and main.runtime_id == runtime and secondary is not None
                and secondary.is_air is True and secondary.runtime_id == row[1])

    async def place_predicted(self, containers, blocks, creative, against, can_build, **options):
        async with self.movement._action_lock:
            if not self.allows_ordinary_input():
                return await self._place_predicted_locked(
                    containers, blocks, creative, against, can_build, options)
        return await observe_placement(containers, blocks, creative, against, **options,
                                       _validate_click=self.allows_ordinary_input)

    async def _place_predicted_locked(self, containers, blocks, creative, against, can_build, options):
        origin = self._prediction
        place = None
        registry = self.session.item_registry
        inventory = containers.inventory
        selection = inventory.selection_revision

        def same_selection():
            return (inventory.selection_revision == selection and not inventory._selection_writes
                    and self.session.item_registry is registry)

        def valid_click():
            return (place is not None and self._placement_current(place)
                    and can_build() and inventory._confirmed_action_slot(inventory.selected_slot) is not None)

        async def click(before_send):
            nonlocal place
            # Public argument validation and the ordinary slot/air
            # baseline have already run in observe_placement.
            face, pos = options["face"], options["click_pos"]
            if (origin is None or origin is not self._prediction or self._resume_cut is None
                    or self._resume_pose is not None or options["replace"] or face != 1
                    or pos is not None and tuple(pos) != (.5, 1., .5)
                    or registry is None or self.session.item_registry is not registry
                    or containers.window is not None or blocks.dimension_id != 0):
                raise _PlacementInputStopped("precondition_failed")
            target = against[0], against[1] + 1, against[2]
            support = origin.against(against)
            baseline = blocks.observed_block(against)
            extra = blocks.observed_block(target, layer=1)
            item = containers.inventory._confirmed_action_slot(containers.inventory.selected_slot)
            name = None if item is None else registry.name_for_id(item.id)
            block = None if name is None else blocks._navigation_support_state(name, ordinary_friction=True)
            expected_id, expected_name = options["expected_runtime_id"], options["expected_block_name"]
            expected_state = None if expected_id is None else blocks._vanilla_state(expected_id)
            if (support is None or baseline is None or baseline.runtime_id != support
                    or blocks._placement_support(against) is not True or extra is None or not extra.is_air
                    or block is None or not plain_placement_state(block.runtime_id)
                    or (expected_id is not None and (expected_state is None or expected_state.name != name
                                                     or not plain_placement_state(expected_id)))
                    or (expected_name is not None and expected_name != name)):
                raise _PlacementInputStopped("precondition_failed")
            # Stand still and aim normally in the one AUTH that can carry
            # the server's next-tick processing of this transaction.
            aim = self.movement._rotation_towards(
                (against[0] + .5, target[1], against[2] + .5), origin.frame.position)
            released = self.movement._last_input_ns
            place = self._placement = _PlacementLane(
                origin, target, replace(origin.frame, look=aim),
                expected_id, expected_name, released + _PREDICTED_PLACE_NS, same_selection, blocks)
            packet = containers._block_click_packet(against, blocks, face=1, click_pos=(.5, 1., .5),
                                                   origin=origin.frame.position)
            try:
                await self._write(packet, before_click=before_send)
            except PermissionError:
                if place.click_entered:
                    raise
                raise _PlacementInputStopped("precondition_failed") from None
            place.click_definite = True

        async def advance(done):
            if not self._placement_current(place):
                raise _PlacementInputStopped("precondition_failed")
            if place.followup.tick is not None:
                return 0
            current = lambda: (not done() and self._placement_current(place)
                               and perf_counter_ns() < place.deadline_ns)
            try:
                await self._submit_frame(place.neutral, current=current, receipt=place.followup)
                return 1
            except Exception as error:
                if place.followup.tick is not None:
                    raise _PlacementInputStopped("send_failed") from None
                if not isinstance(error, PermissionError):
                    raise
            if done():
                return 0
            raise _PlacementInputStopped("precondition_failed")

        try:
            timeout = options["timeout"]
            if isfinite(timeout) and timeout >= 0:
                options = {**options, "timeout": min(timeout, _PLACEMENT_RECEIPT_SECONDS)}
            result = await observe_placement(
                containers, blocks, creative, against, **options, _validate_click=valid_click,
                _owned_click=click, _owned_advance=advance)
            if result.reason == "observations_complete" and not self._placement_current(place):
                return replace(result, reason="precondition_failed")
            return result
        finally:
            self._prediction = None
            if place is not None:
                self.withdraw_ordinary_input()
                self._placement = None

    def _guard_placement(self, write, owner, *, entering):
        place = self._placement
        if (not self._placement_current(place) or not self.packets._navigation_boundary_clear()
                or perf_counter_ns() >= place.deadline_ns):
            raise PermissionError("predicted placement expired")
        b = self.protocol.binding
        if (type(write.packet) is b.InventoryTransactionPacket and not place.click_entered
                and write.before_click is not None):
            if entering:
                write.before_click()
                place.click_entered = True
        elif (type(write.packet) is b.PlayerAuthInputPacket and owner is self.owner
              and place.click_definite and place.followup.tick is None):
            if entering:
                write.require_slot(self.session.clock)
        else:
            raise PermissionError("unregistered predicted placement write")

    def _current(self):
        if self._reason is not None or self._retired:
            return False
        if (self.reader is None or self.reader is not self.packets._reader_task or self.reader.done()
                or self.session._end_state.result is not None or self.session.dimension_id != 0
                or self.session._dimensions.active is not None):
            self._invalidate("navigation_life_changed")
        elif (self.opening is None or self.opening.packets is not self.packets
              or self.opening.player_uuid != self.session.player_uuid
              or self.opening.runtime_id != self.session.player_id
              or self.opening.unique_id != self.session.player_unique_id):
            self._invalidate("original_stance_unavailable")
        elif self.packets._input_owner is not self.owner:
            self._invalidate("navigation_input_owner_lost")
        elif self.controls.invalid:
            self._invalidate("navigation_controls_changed")
        elif self.terrain.invalid:
            self._invalidate("terrain_observation_invalid")
        elif self.program.deadline is not None and asyncio.get_running_loop().time() >= self.program.deadline:
            self._invalidate("navigation_timeout")
        return self._reason is None

    def _before_link(self, packet, raw, owner, *, entering: bool):
        b = self.protocol.binding
        kind = raw.packet_id
        write = self._writing
        if self._placement is not None:
            if kind in (b.InventoryTransactionPacket.ID, b.PlayerAuthInputPacket.ID):
                if write is None:
                    raise PermissionError("unregistered predicted placement write")
                write.validate(packet, raw)
                self._guard_placement(write, owner, entering=entering)
                if entering:
                    write.entered = True
                return
            if kind in (b.ItemStackRequestPacket.ID, b.MobEquipmentPacket.ID):
                raise PermissionError("inventory action conflicts with predicted placement")
        if kind not in (b.PlayerAuthInputPacket.ID, b.SubChunkRequestPacket.ID):
            if kind not in self._position_writes or self.allows_ordinary_input():
                return
            # The original reader must still finish a server dimension handshake.
            if (type(packet) is b.PlayerActionPacket and packet.action == b.PlayerActionType.CHANGE_DIMENSION_ACK
                    and asyncio.current_task() is self.reader and self.session._dimensions.active is not None):
                return
            raise PermissionError("position action lacks a current observed pose")
        if self.allows_ordinary_input():
            return
        if owner is not self.owner or write is None or asyncio.current_task() is not self._task:
            raise PermissionError("unregistered owned navigation write")
        write.validate(packet, raw)
        if not self._current() or not self.controls.current() or not self.terrain.available():
            raise PermissionError("owned navigation authority lost")
        if not self.packets._navigation_boundary_clear():
            self._invalidate("navigation_reader_not_clear")
            raise PermissionError("unapplied PLAY receipt at navigation handoff")
        if type(packet) is b.SubChunkRequestPacket:
            self.terrain.request(raw, epoch=self.packets._ingress_epoch if entering else None,
                                 frames=self.program.sent, terminal=self.program.terminal)
        elif (type(packet) is not b.PlayerAuthInputPacket or self.terrain.current is None
              or not self.terrain.current.received()
              or packet.client_tick != self.movement._tick or write.slot is None):
            raise PermissionError("input lacks the current original terrain receipt and slot")
        elif entering:
            write.require_slot(self.session.clock)
        if entering:
            write.entered = True

    async def _write(self, packet, *, slot=None, receipt=None, before_click=None):
        if self._writing is not None:
            raise PermissionError("overlapping owned writes")
        write = self._writing = _LinkWrite(packet, self.protocol.encode(packet), slot, before_click)
        try:
            if slot is not None:
                await self.movement._submit_auth(packet, receipt)
            else:
                await self.packets.send(packet, _input_owner=self.owner)
            if not write.entered:
                self._invalidate("navigation_write_unregistered")
                raise PermissionError("navigation write did not enter link")
        except BaseException as error:
            if write.entered and self._placement is None:
                self._invalidate("navigation_write_uncertain")
                if isinstance(error, Exception):
                    raise _UncertainNavigationWrite from error
            raise
        finally:
            self._writing = None

    def _observe(self, raw):
        try:
            self._observe_original(raw)
        except Exception:
            # Other subscribers retain their existing exception handling, but
            # this action must never continue after a failed own observation.
            self._invalidate("terrain_observation_invalid")
            raise

    def _observe_original(self, raw):
        epoch = self.packets._original_ingress(raw)
        if epoch is None or self._reason is not None or self._retired or self.opening is None:
            return
        protocol = self.protocol
        b = protocol.binding
        kind = raw.packet_id
        if kind in self._life_events:
            self._invalidate("navigation_life_changed")
            return
        if kind in self._correction_events:
            self._invalidate("navigation_prediction_corrected")
            return
        if (reason:=self._observe_context(raw)) is not None:
            self._invalidate(reason)
            return
        self._changed.set()
        if kind not in self._pose_events and not (self.terrain.count and (kind in self._edit_events or kind==b.SubChunkPacket.ID)):
            return
        try:
            packet=self._canonical_observation(raw)
            if kind in self._pose_events:
                if (reason:=self._pose_change(kind,packet)) is not None:
                    self._invalidate(reason)
            elif kind == b.SubChunkPacket.ID:
                if (reason := self.terrain.receive(packet, raw, epoch)) is not None:
                    self._invalidate(reason)
            else:
                moved = bool(self.program.sent) and self._same_original_life()
                if (reason := self.terrain.edited(packet, epoch, moved=moved)) is not None:
                    self._invalidate(reason)
        except (DecodeError, TypeError, ValueError):
            self._invalidate("terrain_observation_invalid")

    def _navigation_result(self):
        status = "stopped" if self._reason == "navigation_stopped" else "unknown"
        terminal = self.program.terminal
        predicted = (terminal.position if self._reason == "effect_unobserved"
                     and terminal is not None and terminal.neutral else None)
        program = self.program
        charged = program.charged
        moving = program.moving + int(program.uncertain is not None and not program.uncertain.neutral)
        return NavigationResult(status, program.sent, reason=self._reason,
                                input_release_unconfirmed=program.release_unconfirmed,
                                input_attempted=program.attempted, movement_attempted=program.attempted_motion,
                                charged_ticks=charged, budget_ticks_charged=charged, cleanup_ticks_charged=0,
                                input_frames_handed_off=charged, movement_frames_handed_off=moving,
                                release_frames_handed_off=charged - moving,
                                predicted_end_position=predicted,
                                predicted_waypoints=tuple(self.program.waypoints) if predicted is not None else (),
                                terrain_update=self.terrain.result(), plan_failure=self._plan_failure)

    async def _wait(self, predicate):
        while self._current() and not predicate():
            self._changed.clear()
            await self._changed.wait()
        if not self._current():
            raise PermissionError("owned navigation authority lost")

    async def _wait_boundary(self):
        while self._current() and not self.packets._navigation_boundary_clear():
            await self._interruptible_wait(self.packets._wait_navigation_reader_idle())
        if not self._current():
            raise PermissionError("owned navigation authority lost")

    async def _wait_input_slot(self, after_tick: int, earliest_ns: int, *, current=None) -> tuple[int, int, int]:
        clock = self.session.clock
        interruptible = current is None
        current = self._current if current is None else current
        async def wait(coroutine):
            return await self._interruptible_wait(coroutine) if interruptible else await coroutine
        while current():
            if not self.packets._navigation_boundary_clear():
                await wait(self.packets._wait_navigation_reader_idle())
                continue
            tick = clock.get_tick()
            if tick <= after_tick:
                await wait(clock.wait_until_tick(after_tick + 1))
                continue
            deadline_ns = clock.deadline_ns
            now_ns = perf_counter_ns()
            if _skip_expired_input_slots(deadline_ns, now_ns) != deadline_ns:
                after_tick = tick
                continue
            if now_ns < earliest_ns:
                # Wait only the remainder of the current input cadence,
                # then reread the executed slot and its authority.
                await wait(sleep((earliest_ns - now_ns) / 1_000_000_000))
                continue
            return tick, deadline_ns, earliest_ns
        raise PermissionError("owned navigation authority lost")

    async def _read_stage(self, query: SectionQuery):
        cut = self.terrain.pending
        if cut is None or query is not cut.query:
            raise NoDryRoute("frontier_scope_unavailable")
        initial = not self.terrain.count
        if initial:
            await self._wait(lambda: self.controls.current() and self.terrain.allows(query))
        elif not self.terrain.allows(query):
            raise NoDryRoute("frontier_terrain_unavailable")
        await self._wait_boundary()
        if not initial and not self.terrain.allows(query):
            raise NoDryRoute("frontier_terrain_unavailable")
        await self._write(cut.query.packet(self.protocol))
        await self._wait(cut.received)
        return cut.receipt[0]

    async def _submit_frame(self, frame, *, current=None, receipt=None):
        # Only expiration before transport permits another slot for this frame.
        packet = frame.packet(self.protocol, self.movement._tick)
        navigation = receipt is None
        receipt = receipt or InputReceipt()
        tick = self._last_clock_tick
        if tick is None:
            tick = self.session.clock.get_tick()
        while True:
            slot = await self._wait_input_slot(tick, self.program.next_input_ns, current=current)
            try:
                if navigation:
                    self.program.attempting(frame)
                await self._write(packet, slot=slot, receipt=receipt)
            except _ExpiredNavigationSlot:
                tick = slot[0]
                continue
            except BaseException:
                # Placement uses its own follow-up receipt after navigation has retired.
                if navigation:
                    self.program.interrupted(frame, receipt)
                raise
            self._last_clock_tick = slot[0]
            self.program.next_input_ns = self.movement._last_input_ns + TICK_PERIOD_NS
            return

    async def _execute(self, plan, goal, ticks):
        """Resume compilation only after the reader or transport has completed."""
        program = self.program
        steps = program.compile(plan, goal, ticks)
        reply = None
        while self._current():
            try:
                step = steps.send(reply)
            except StopIteration as finished:
                self._prediction = finished.value
                self._invalidate("effect_unobserved")
                return
            if isinstance(step, SectionQuery):
                reply = await self._read_stage(step)
                await self._wait_boundary()
                continue
            frames = step.frames
            if not frames or not frames[-1].neutral:
                raise NoDryMotion("frontier_handoff_unavailable")
            if len(frames) > program.remaining:
                raise NoDryMotion("input_budget")
            await self._wait_boundary()
            for frame in frames:
                await self._submit_frame(frame)
                program.confirmed(frame)
                if not self._current():
                    return
            if step.settle:
                program.next_input_ns = self.movement._last_input_ns + _DYNAMIC_SETTLE_NS
            program.history = forward_tail(program.history, frames)
            reply = None

    def _opening_plan(self, goal, *, long_program=False):
        ready, look = self.opening.ready, self.opening.look
        try:
            return DryActionPlan.from_opening(ready, look, goal)
        except ValueError as error:
            if type(goal) not in (XZGoal, NearXZGoal):
                raise
            if long_program and type(goal) is NearXZGoal and str(error) == "near_goal_stance_unobserved":
                raise
        return initial_frontier(ready, look, goal if type(goal) is NearXZGoal else goal.position)

    async def navigate(self, goal, *, ticks: int, timeout: float, ordered=False) -> NavigationResult:
        if self._used:
            return NavigationResult("unknown", 0, reason="owned_navigation_retired")
        if (type(ticks) is not int or not 4 < ticks < 2**64
                or not ordered and type(goal) not in (XZGoal, FootGoal, NearXZGoal)):
            return NavigationResult("unknown", 0, reason="owned_navigation_options_unsupported")
        plan = None
        if ordered or ticks > _MAX_PROGRAM_FRAMES:
            if self.opening is None or ordered and ticks > _MAX_PROGRAM_FRAMES:
                return NavigationResult("unknown", 0, reason="owned_navigation_options_unsupported")
            try:
                plan = (DryWaypointPlan.from_opening(self.opening.ready, self.opening.look, goal)
                        if ordered else self._opening_plan(goal, long_program=True))
            except ValueError as error:
                reason = str(error)
                if not ordered and not (type(goal) is NearXZGoal and reason == "near_goal_stance_unobserved"):
                    reason = "owned_navigation_options_unsupported"
                return NavigationResult("unknown", 0, reason=reason)
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("navigation timeout must be positive and finite")
        self._used = True
        self._task = asyncio.current_task()
        self._action_done.clear()
        context = _navigation_context.set(self)
        self.program.deadline = asyncio.get_running_loop().time() + timeout
        acquired = False
        try:
            async with asyncio.timeout(timeout):
                await self._interruptible_wait(self.movement._action_lock.acquire(),
                                               release_on_abort=self.movement._action_lock.release)
                acquired = True
                if not self._current():
                    return self._navigation_result()
                if plan is None:
                    plan = self._opening_plan(goal)
                await self._execute(plan, goal, ticks)
        except asyncio.CancelledError as error:
            self._invalidate("navigation_cancelled")
            error.navigation_result = self._navigation_result()
            raise
        except TimeoutError:
            self._invalidate("navigation_timeout")
        except (ValueError, PermissionError, ConnectionError) as error:
            if self._reason is None:
                self._plan_failure = getattr(error, "plan_failure", None)
            self._invalidate(str(error) if not isinstance(error, PermissionError) else "navigation_wire_rejected")
        except _UncertainNavigationWrite:
            # _write records uncertainty without replacing an earlier invalidation.
            pass
        finally:
            try:
                self._retire()
            finally:
                if acquired:
                    self.movement._action_lock.release()
                self._task = None
                _navigation_context.reset(context)
                self._action_done.set()
        return self._navigation_result()
