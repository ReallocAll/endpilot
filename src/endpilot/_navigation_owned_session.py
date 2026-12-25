"""A single dry action on the original session's existing typed input lane."""

import asyncio
from asyncio import sleep
from collections import Counter
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from math import isfinite
from time import perf_counter_ns

from bedrock_protocol import DecodeError

from ._navigation_corridor import OpenPassageRiseRoute
from ._navigation_dry_action import DryActionPlan, NeedLowerHeight, NeedUpperHeight, NeedSupplementalRead, dry_opening_cell
from ._navigation_dry_sequence import DryWaypointPlan, submit_dry_waypoint_legs
from ._navigation_frontier import (
    InitialFrontier, _goal_progress, _route_owners, _route_phases, _with_plan_failure, finish_frontier, finish_near_frontier,
    initial_frontier, propose_frontier,
)
from ._navigation_motion import DryFrame, NoDryMotion, _MAX_PROGRAM_FRAMES, forward_tail
from ._navigation_opening import OpeningCapture
from ._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute
from ._navigation_predicted_place import LevelPlacementOrigin, level_placement_origin, plain_placement_state
from ._navigation_sections import SectionQuery
from ._navigation_sand import _SAND, UnprovedSand, has_registered_halo_candidate, prove_sand_backing
from ._navigation_terrain import (
    Cell, TerrainFit, RegisteredHalo, _dry_primary, _dry_states, _equivalent_stock_floor, fit_roles, fit_standing, standing_box,
)
from .block_data import _vanilla_state_properties, vanilla_block_state
from .blocks import BlockState, Blocks
from .client_clock import TICK_PERIOD_NS, _skip_expired_input_slots
from .navigation import FootGoal, NearXZGoal, NavigationObservation, NavigationResult, NavigationStart, NavigationTerrainUpdate, XZGoal
from .placement import _PlacementInputStopped, observe_placement
from .protocol import RawPacket


# Calibrated candidate, not an observed rest or arrival guarantee.
_DYNAMIC_SETTLE_NS = 4 * TICK_PERIOD_NS
# Keep the predicted action adjacent to the original stream. After the one
# follow-up frame, wait for receipts only, not more synthetic rest frames.
_PREDICTED_PLACE_NS = 6 * TICK_PERIOD_NS
_PLACEMENT_RECEIPT_SECONDS = 1.


# Only the exact stock grass/dirt floor pair is equivalent for this geometry.
# Mining, placement and other block behavior are not equivalent.


_navigation_context = ContextVar("owned_navigation_context", default=None)


@dataclass(frozen=True, slots=True)
class _LevelDependency:
    # A complete legal prior row without a secondary layer is required
    # before this entry can exist. The epoch is its latest observation.
    primary: int
    epoch: int
    role: str


def _xyz(position):
    return position.x, position.y, position.z


class DryPublication:
    """Current announced stock Overworld section limits, from original reads."""

    def __init__(self, protocol):
        self.protocol = protocol
        self.bounds = None
        self.columns = {}
        self.invalid = False

    def published(self, x, z):
        box = self.bounds
        return box is not None and box[0] <= x <= box[1] and box[2] <= z <= box[3]

    def allows(self, query):
        return not self.invalid and all(
            self.published(x, z) and -4 <= y < self.columns.get((x, z), -4)
            for x, y, z in query.keys
        )

    def observe(self, raw):
        b = self.protocol.binding
        kind = raw.packet_id
        if kind not in (b.NetworkChunkPublisherUpdatePacket.ID, b.LevelChunkPacket.ID,
                        b.DimensionDataPacket.ID):
            return None
        try:
            packet = self.protocol.decode(raw)
            if raw.header != kind or self.protocol.encode(packet) != raw:
                raise ValueError("noncanonical publication")
            if kind == b.NetworkChunkPublisherUpdatePacket.ID:
                x, _, z = _xyz(packet.position)
                radius = int(packet.radius)
                self.bounds = ((x - radius) >> 4, (x + radius) >> 4,
                               (z - radius) >> 4, (z + radius) >> 4)
                self.columns = {key: end for key, end in self.columns.items() if self.published(*key)}
            elif kind == b.DimensionDataPacket.ID:
                if any(int(data.dimension_type) == 0 and (data.min_y, data.height_range) != (-64, 384)
                       for data in packet.dimension_definitions.values()):
                    self.invalid = True
            elif int(packet.dimension_id) == 0 and not packet.is_client_biome_update:
                column = packet.pos.x, packet.pos.z
                if self.bounds is not None and not self.published(*column):
                    return None
                limit = packet.client_request_sub_chunk_limit
                if (not packet.cache_enabled and packet.sub_chunks_count == 0
                        and limit is not None and -1 <= limit <= 24):
                    self.columns[column] = 20 if limit == -1 else -4 + limit
                    if len(self.columns) > 4096:
                        self.invalid = True
                else:
                    self.columns.pop(column, None)
                return column
        except (DecodeError, TypeError, ValueError):
            self.invalid = True
        return None


class DryJoinCapture:
    """Original JOIN evidence, before any startup packet replay."""

    def __init__(self, packets):
        self.opening = OpeningCapture(packets)
        self.publication = DryPublication(packets.protocol)

    def original(self, raw):
        self.opening.original(raw)
        self.publication.observe(raw)


class _UncertainNavigationWrite(Exception):
    """The link was entered without a definite completed write."""


class _ExpiredNavigationSlot(Exception):
    """An input's selected clock slot expired before the link was entered."""


@dataclass(frozen=True, slots=True)
class _ReadCut:
    query: SectionQuery
    required_owners: frozenset[Cell]
    backing_only: bool = False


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
    packet: object = None
    raw: RawPacket | None = None
    sender: asyncio.Task | None = None
    before_click: Callable[[], None] | None = None
    click_entered: bool = False
    click_definite: bool = False
    neutral_entered: bool = False
    neutral_definite: bool = False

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
        self.publication = capture.publication
        self.owner = movement._input_owner
        self.packets._install_owned_navigation_guard(
            self.owner, self._before_link, on_link_failure=self._ordinary_link_failed)
        b = self.protocol.binding
        self._position_writes = frozenset(kind.ID for kind in (
            b.InventoryTransactionPacket, b.InteractPacket, b.PlayerActionPacket,
            b.MovePlayerPacket, b.RequestAbilityPacket,
        ))
        self._resume_cut = None
        self._resume_pose = None
        self._resume_unsubscribe = None
        self._ordinary = False
        self._last_definite_frame = None
        self._predicted_waypoints = ()
        self._last_definite_slot = None
        self._prediction = None
        self._placement = None
        self.reader = None
        self._changed = asyncio.Event()
        self._invalidated = asyncio.Event()
        self._action_done = asyncio.Event()
        self._action_done.set()
        self._reason = None
        self._terrain_notice = None
        self._plan_failure = None
        self._used = False
        self._retired = False
        self._task = None
        self._deadline = None
        self._plan = None
        self._read_cuts: list[_ReadCut] = []
        self._dynamic = False
        self._query: SectionQuery | None = None
        self._reply = None
        self._reply_epoch = None
        self._reply_rows = None
        self._request_epoch = None
        self._reads: list[tuple[SectionQuery, int]] = []
        self._registered_owners = set()
        self._watched_owners = set()
        self._dirty_fringe = set()
        self._level_dependencies: dict[Cell, _LevelDependency] = {}
        self._handoff: tuple[DryFrame, int] | None = None
        self._backing_source = None
        self._backing_ready = False
        self._expected_packet = None
        self._expected_raw = None
        self._entered = False
        self._input_slot: tuple[int, int, int] | None = None
        self._definite_frames = 0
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
        self._reply_rows = None
        self._level_dependencies.clear()
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        terminal = self._last_definite_frame
        if (self._reason == "effect_unobserved" and terminal is not None
                and not (terminal.effort or terminal.jump_edge) and terminal.delta == (0., 0., 0.)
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
                or not self.controls.current() or self.publication.invalid
                or any(not self.publication.allows(query) for query, _ in self._reads)):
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

    def _observe_resume_pose(self, raw):
        epoch = self.packets._original_ingress(raw)
        if epoch is None:
            return
        b = self.protocol.binding
        kind = raw.packet_id
        if self._ordinary:
            if (not self._same_original_life() or kind in (
                    b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID, b.DeathInfoPacket.ID,
                    b.StartGamePacket.ID, b.RespawnPacket.ID)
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
        if not self._same_original_life() or kind in (
            b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID, b.DeathInfoPacket.ID,
            b.StartGamePacket.ID, b.RespawnPacket.ID, b.CorrectPlayerMovePredictionPacket.ID,
            b.ServerPlayerPostMovePositionPacket.ID, b.SetActorLinkPacket.ID,
        ):
            self.withdraw_ordinary_input()
            return
        self.controls.observe(raw, self.opening.runtime_id, self.opening.unique_id)
        if not self.controls.current():
            self.withdraw_ordinary_input()
            return
        replaced = self.publication.observe(raw)
        if (self.publication.invalid or any(
            not self.publication.allows(query) or replaced is not None
            and any((x, z) == replaced for x, _, z in query.keys)
            for query, _ in self._reads
        )):
            self.withdraw_ordinary_input()
            return
        if kind == b.SubChunkPacket.ID:
            packet = self.protocol.decode(raw)
            if (raw.header != kind or self.protocol.encode(packet) != raw
                    or int(packet.dimension_type) == 0 and self._matching_reads(packet, epoch)):
                self.withdraw_ordinary_input()
            return
        if kind in (b.UpdateBlockPacket.ID, b.UpdateBlockSyncedPacket.ID,
                    b.UpdateSubChunkBlocksPacket.ID, b.BlockActorDataPacket.ID, b.BlockEventPacket.ID):
            packet = self.protocol.decode(raw)
            if raw.header != kind or self.protocol.encode(packet) != raw:
                self.withdraw_ordinary_input()
                return
            place = self._placement
            for pos in self._edited_cells(packet):
                if (place is not None and place.click_entered and pos == place.target
                        and type(packet) is b.UpdateBlockPacket and int(packet.layer) == 0
                        and place.expects(packet.runtime_id)):
                    # The one admitted inert cube is outside the protected
                    # body; its actual primary-layer receipt is not floor drift.
                    continue
                if pos in self._watched_owners or place is not None and pos in place.origin.rows:
                    if not self._same_placement_row(place, packet, pos):
                        self.withdraw_ordinary_input()
                        break
                if self._prediction is not None and pos in self._prediction.rows:
                    self._prediction = None
            return
        if kind not in (
            b.MovePlayerPacket.ID, b.MoveActorAbsolutePacket.ID, b.MoveActorDeltaPacket.ID,
            b.SetActorMotionPacket.ID, b.SetHealthPacket.ID, b.RemoveActorPacket.ID,
            b.SetPlayerGameTypePacket.ID, b.UpdatePlayerGameTypePacket.ID, b.PlayStatusPacket.ID,
        ):
            return
        try:
            packet = self.protocol.decode(raw)
            if raw.header != kind or self.protocol.encode(packet) != raw:
                raise ValueError("noncanonical pose report")
            if kind == b.MovePlayerPacket.ID:
                if packet.player_id != self.opening.runtime_id:
                    return
                position = _xyz(packet.pos)
                rotation = packet.rot.x, packet.rot.y
                observation = self.movement.position_observation
                if (self._placement is None and packet.tick == tick and int(packet.reset_position) == 0 and packet.on_ground
                        and not packet.riding_id and all(map(isfinite, position + rotation))
                        and observation is not None and observation.source == "MovePlayer"
                        and observation.position == position):
                    self._resume_pose = observation, rotation
                    return
            elif kind in (b.MoveActorAbsolutePacket.ID, b.MoveActorDeltaPacket.ID):
                if packet.move_data.runtime_id not in (0, self.opening.runtime_id):
                    return
            elif kind == b.SetActorMotionPacket.ID:
                if packet.runtime_id not in (0, self.opening.runtime_id) or not any(_xyz(packet.motion)):
                    return
            elif kind == b.RemoveActorPacket.ID:
                if packet.entity_id != self.opening.unique_id:
                    return
            elif kind == b.SetHealthPacket.ID:
                if packet.health > 0:
                    return
            elif kind == b.UpdatePlayerGameTypePacket.ID:
                if packet.target_player != self.opening.unique_id:
                    return
            elif kind == b.PlayStatusPacket.ID:
                if int(packet.status) != 3:
                    return
        except (DecodeError, TypeError, ValueError):
            pass
        self.withdraw_ordinary_input()

    def has_predicted_placement(self):
        return self._placement is not None or (
            self._prediction is not None and not self.allows_ordinary_input())

    def _placement_current(self, place):
        return (place is not None and self._placement is place and self._resume_cut is not None
                and self._same_original_life() and self.controls.current()
                and self.movement._action_lock.locked() and place.selection_current()
                and all(self.publication.allows(query) for query, _ in self._reads))

    def _same_placement_row(self, place, packet, pos):
        # Stock can re-announce neighboring values with the placement
        # receipt. This exception is for receipt collection *after* the
        # final write only; it can never authorize any further input.
        if (place is None or not place.click_definite or not place.neutral_definite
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

    async def place_predicted(self, containers, blocks, creative, against, held_slot, can_build, **options):
        async with self.movement._action_lock:
            if not self.allows_ordinary_input():
                return await self._place_predicted_locked(
                    containers, blocks, creative, against, held_slot, can_build, options)
        return await observe_placement(containers, blocks, creative, against, **options,
                                       _validate_click=self.allows_ordinary_input)

    async def _place_predicted_locked(self, containers, blocks, creative, against, held_slot, can_build, options):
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
                    and can_build() and held_slot(inventory, inventory.selected_slot) is not None)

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
            item = held_slot(containers.inventory, containers.inventory.selected_slot)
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
            _, released = self._last_definite_slot
            place = self._placement = _PlacementLane(
                origin, target, replace(origin.frame, look=aim),
                expected_id, expected_name, released + _PREDICTED_PLACE_NS, same_selection, blocks)
            packet = containers._block_click_packet(against, blocks, face=1, click_pos=(.5, 1., .5),
                                                   origin=origin.frame.position)
            try:
                await self._write_placement(place, packet, before_send=before_send)
            except PermissionError:
                if place.click_entered:
                    raise
                raise _PlacementInputStopped("precondition_failed") from None
            place.click_definite = True

        async def advance(done):
            if not self._placement_current(place):
                raise _PlacementInputStopped("precondition_failed")
            if place.neutral_entered:
                return 0
            current = lambda: (not done() and self._placement_current(place)
                               and perf_counter_ns() < place.deadline_ns)
            clock_tick, released = self._last_definite_slot
            while current():
                try:
                    self._input_slot = await self._wait_input_slot(
                        clock_tick, released + TICK_PERIOD_NS, current=current)
                    clock_tick = self._input_slot[0]
                    # This placement link needs the one following AUTH;
                    # neither a missing receipt nor a late write is retried.
                    await self._write_placement(place, place.neutral.packet(self.protocol, self.movement._tick))
                    place.neutral_definite = True
                    return 1
                except _ExpiredNavigationSlot:
                    continue
                except Exception as error:
                    if place.neutral_entered:
                        raise _PlacementInputStopped("send_failed") from None
                    if isinstance(error, PermissionError):
                        break
                    raise
                finally:
                    self._input_slot = None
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

    async def _write_placement(self, place, packet, *, before_send=None):
        place.packet = packet
        place.raw = self.protocol.encode(packet)
        place.sender = asyncio.current_task()
        place.before_click = before_send
        try:
            if before_send is not None:
                await self.packets.send(packet)
            else:
                await self.movement._send_typed_input(packet)
        finally:
            place.packet = place.raw = place.sender = place.before_click = None

    def _guard_placement(self, packet, raw, owner, *, entering):
        place = self._placement
        b = self.protocol.binding
        if (packet is not place.packet or raw != place.raw or asyncio.current_task() is not place.sender
                or not self._placement_current(place) or not self.packets._navigation_boundary_clear()
                or perf_counter_ns() >= place.deadline_ns):
            raise PermissionError("unregistered predicted placement write")
        if (type(packet) is b.InventoryTransactionPacket and not place.click_entered
                and place.before_click is not None):
            if entering:
                # Mark possible submission only after the last link check;
                # no authority check follows this callback before transport.
                place.before_click()
                place.click_entered = True
            return
        if (type(packet) is b.PlayerAuthInputPacket and owner is self.owner and place.click_definite
                and not place.neutral_entered and self._input_slot is not None
                and packet.client_tick == self.movement._tick):
            if entering:
                self._enter_input_slot()
                place.neutral_entered = True
            return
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
        elif self.publication.invalid:
            self._invalidate("terrain_observation_invalid")
        elif self._deadline is not None and asyncio.get_running_loop().time() >= self._deadline:
            self._invalidate("navigation_timeout")
        return self._reason is None

    def _before_link(self, packet, raw, owner, *, entering: bool):
        b = self.protocol.binding
        kind = raw.packet_id
        if self._placement is not None:
            if kind in (b.InventoryTransactionPacket.ID, b.PlayerAuthInputPacket.ID):
                return self._guard_placement(packet, raw, owner, entering=entering)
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
        if (owner is not self.owner or asyncio.current_task() is not self._task
                or packet is not self._expected_packet or raw != self._expected_raw
                or self._entered):
            raise PermissionError("unregistered owned navigation write")
        if (not self._current() or not self.controls.current() or self._query is None
                or not self.publication.allows(self._query)
                or any(not self.publication.allows(query) for query, _ in self._reads)
                or (self._dynamic and self._reads and len(self._reads) < len(self._read_cuts)
                    and not self.publication.allows(self._read_cuts[len(self._reads)].query))):
            raise PermissionError("owned navigation authority lost")
        if not self.packets._navigation_boundary_clear():
            self._invalidate("navigation_reader_not_clear")
            raise PermissionError("unapplied PLAY receipt at navigation handoff")
        if type(packet) is b.SubChunkRequestPacket:
            index = len(self._reads)
            if (self._request_epoch is not None or index >= len(self._read_cuts)
                    or self._query is not self._read_cuts[index].query
                    or raw != self.protocol.encode(self._query.packet(self.protocol))
                    or len(self._registered_owners | self._query.owners) > 4096
                    or any(not set(query.keys).isdisjoint(self._query.keys) for query, _ in self._reads)):
                raise PermissionError("terrain request is not the next disjoint registered cut")
            if self._read_cuts[index].backing_only:
                # Observation-only extension: exactly one proved original
                # receipt, before *any* player input. This is not a
                # movement handoff or a fabricated neutral frame.
                if (index != 1 or self._dynamic or self._plan.stages
                        or self._definite_frames or self._handoff is not None
                        or self._backing_source is None
                        or self._backing_source[0] is not self._reads[0][0]
                        or self._backing_source[1] != self._reads[0][1]):
                    raise PermissionError("backing read has no original opening receipt")
            elif index:
                if self._handoff is None:
                    raise PermissionError("frontier read has no definite neutral handoff")
                terminal, tick = self._handoff
                if (tick != self._definite_frames or terminal.effort or terminal.jump_edge
                        or terminal.delta != (0., 0., 0.)):
                    raise PermissionError("frontier read has no definite neutral handoff")
            if entering:
                self._request_epoch = self.packets._ingress_epoch
                self._reads.append((self._query, self._request_epoch))
                self._registered_owners.update(self._query.owners)
                self._watched_owners.update(self._read_cuts[index].required_owners)
                self._handoff = None
        elif (type(packet) is not b.PlayerAuthInputPacket or self._reply is None
              or self._request_epoch is None
              or (self._backing_source is not None and not self._backing_ready)
              or packet.client_tick != self.movement._tick or self._input_slot is None):
            raise PermissionError("input lacks the current original terrain receipt and slot")
        elif entering:
            self._enter_input_slot()
        if entering:
            self._entered = True

    def _enter_input_slot(self):
        clock_tick, deadline_ns, earliest_ns = self._input_slot
        clock = self.session.clock
        now_ns = perf_counter_ns()
        if (clock.get_tick() != clock_tick or clock.deadline_ns != deadline_ns
                or now_ns < earliest_ns
                or _skip_expired_input_slots(deadline_ns, now_ns) != deadline_ns):
            # This is provably before link entry; the frame is still unsent.
            raise _ExpiredNavigationSlot
        # Publish the entered tick before transport can suspend and PLAY
        # can observe a correction for it. An uncertain write burns it.
        self.movement._tick += 1

    async def _write(self, packet):
        self._expected_packet = packet
        self._expected_raw = self.protocol.encode(packet)
        self._entered = False
        try:
            if type(packet) is self.protocol.binding.PlayerAuthInputPacket:
                await self.movement._send_typed_input(packet)
            else:
                await self.packets.send(packet, _input_owner=self.owner)
        except Exception as error:
            if self._entered:
                self._invalidate("navigation_write_uncertain")
                raise _UncertainNavigationWrite from error
            raise
        except BaseException:
            if self._entered:
                self._invalidate("navigation_write_uncertain")
            raise
        finally:
            self._expected_packet = self._expected_raw = None
        if not self._entered:
            self._invalidate("navigation_write_unregistered")
            raise PermissionError("navigation write did not enter link")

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
        if kind in (b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID, b.DeathInfoPacket.ID,
                    b.StartGamePacket.ID):
            self._invalidate("navigation_life_changed")
            return
        if kind in (b.CorrectPlayerMovePredictionPacket.ID, b.ServerPlayerPostMovePositionPacket.ID):
            self._invalidate("navigation_prediction_corrected")
            return
        self.controls.observe(raw, self.opening.runtime_id, self.opening.unique_id)
        if self.controls.invalid:
            self._invalidate("navigation_controls_changed")
            return
        replaced = self.publication.observe(raw)
        active = bool(self._reads)
        if self.publication.invalid:
            self._invalidate("terrain_observation_invalid")
            return
        if active:
            if replaced is not None and any((x, z) == replaced
                                            for query, _ in self._reads for x, _, z in query.keys):
                self._invalidate("terrain_column_replaced")
                return
            if any(not self.publication.allows(query) for query, _ in self._reads):
                self._invalidate("terrain_publication_lost")
                return
            if ((self._dynamic or self._backing_source is not None)
                    and len(self._reads) < len(self._read_cuts)
                    and not self.publication.allows(self._read_cuts[len(self._reads)].query)):
                self._invalidate("terrain_publication_lost")
                return
        self._changed.set()
        pose_events = (b.RespawnPacket.ID, b.MovePlayerPacket.ID, b.MoveActorAbsolutePacket.ID,
                       b.MoveActorDeltaPacket.ID, b.SetActorMotionPacket.ID,
                       b.SetPlayerGameTypePacket.ID, b.UpdatePlayerGameTypePacket.ID,
                       b.SetHealthPacket.ID, b.RemoveActorPacket.ID, b.SetActorLinkPacket.ID,
                       b.PlayStatusPacket.ID)
        edit_events = (b.UpdateBlockPacket.ID, b.UpdateBlockSyncedPacket.ID,
                       b.UpdateSubChunkBlocksPacket.ID, b.BlockActorDataPacket.ID, b.BlockEventPacket.ID)
        if kind not in pose_events and not (active and kind in (*edit_events, b.SubChunkPacket.ID)):
            return
        try:
            packet = protocol.decode(raw)
            if raw.header != kind or protocol.encode(packet) != raw:
                raise ValueError("noncanonical navigation observation")
            if kind == b.RespawnPacket.ID:
                if packet.runtime_id in (0, self.opening.runtime_id):
                    self._invalidate("navigation_life_changed")
            elif kind in (b.SetPlayerGameTypePacket.ID, b.UpdatePlayerGameTypePacket.ID):
                if (kind == b.SetPlayerGameTypePacket.ID
                        or packet.target_player == self.opening.unique_id):
                    if packet.player_game_type.name != "SURVIVAL":
                        self._invalidate("navigation_controls_changed")
            elif kind == b.SetHealthPacket.ID:
                if packet.health <= 0:
                    self._invalidate("navigation_life_changed")
            elif kind == b.RemoveActorPacket.ID:
                if packet.entity_id == self.opening.unique_id:
                    self._invalidate("navigation_life_changed")
            elif kind == b.SetActorLinkPacket.ID:
                if self.opening.unique_id in (packet.link.a, packet.link.b):
                    self._invalidate("navigation_pose_changed")
            elif kind == b.PlayStatusPacket.ID:
                if int(packet.status) == 3:
                    self._invalidate("navigation_life_changed")
            elif kind == b.MovePlayerPacket.ID:
                if packet.player_id in (0, self.opening.runtime_id):
                    self._invalidate("navigation_pose_changed")
            elif kind in (b.MoveActorAbsolutePacket.ID, b.MoveActorDeltaPacket.ID):
                if packet.move_data.runtime_id in (0, self.opening.runtime_id):
                    self._invalidate("navigation_pose_changed")
            elif kind == b.SetActorMotionPacket.ID:
                if packet.runtime_id in (0, self.opening.runtime_id) and any(_xyz(packet.motion)):
                    self._invalidate("navigation_pose_changed")
            elif kind == b.SubChunkPacket.ID:
                if int(packet.dimension_type) != 0:
                    return
                center, keys = self._reply_geometry(packet)
                matches = self._matching_reads(packet, epoch, geometry=(center, keys))
                if not matches:
                    return
                if self._backing_source is not None:
                    # Two vertical single-section queries can share a
                    # canonical center while their exact Y offsets differ.
                    # Only a complete exact current key/offset set may
                    # disambiguate that center, and old-key overlap never can.
                    offsets = {_xyz(entry.sub_chunk_pos_offset) for entry in packet.sub_chunk_data}
                    exact = [(query, cut) for query, cut in matches
                             if center == query.center and keys == set(query.keys)
                             and offsets == set(query.offsets)
                             and len(packet.sub_chunk_data) == len(query.keys)]
                    if (len(exact) != 1 or exact[0][0] is not self._query
                            or exact[0][1] != self._request_epoch or self._reply is not None
                            or any(query is not self._query and not keys.isdisjoint(query.keys)
                                   for query, _ in matches)):
                        self._invalidate("terrain_receipt_replaced")
                    else:
                        self._reply, self._reply_epoch = raw, epoch
                elif (len(matches) != 1 or matches[0][0] is not self._query
                        or matches[0][1] != self._request_epoch or self._reply is not None):
                    # The retained earlier cut remains watched. A replacement
                    # cannot be interpreted as the reply to a new disjoint read.
                    self._invalidate("terrain_receipt_replaced")
                else:
                    self._reply, self._reply_epoch = raw, epoch
            else:
                primary = self._ordinary_primary_members(packet)
                for pos in self._edited_cells(packet):
                    if (self._reannounced_primary(packet, pos, epoch)
                            or pos in primary and self._same_level_dependency(pos, primary[pos], epoch)):
                        continue
                    first = self._reason is None
                    self._observe_owner_change(pos)
                    if first and self._reason == "terrain_cell_changed":
                        self._terrain_notice = self._terrain_notice_at(packet, pos)
        except (DecodeError, TypeError, ValueError):
            self._invalidate("terrain_observation_invalid")

    @staticmethod
    def _reply_geometry(packet):
        x, y, z = center = _xyz(packet.center_pos)
        keys = {(x + offset.x, y + offset.y, z + offset.z)
                for entry in packet.sub_chunk_data for offset in (entry.sub_chunk_pos_offset,)}
        return center, keys

    def _matching_reads(self, packet, epoch, *, geometry=None):
        center, keys = self._reply_geometry(packet) if geometry is None else geometry
        return [(query, cut) for query, cut in self._reads if epoch > cut
                and (center == query.center or not keys.isdisjoint(query.keys))]

    def _edited_cells(self, packet):
        if type(packet) is self.protocol.binding.UpdateSubChunkBlocksPacket:
            return (_xyz(change.pos) for layer in (packet.blocks_changed.standards, packet.blocks_changed.extras)
                    for change in layer)
        return (_xyz(packet.pos),)

    def _ordinary_primary_members(self, notice):
        b = self.protocol.binding
        if type(notice) is b.UpdateBlockPacket:
            return {_xyz(notice.pos): int(notice.runtime_id)} if int(notice.layer) == 0 else {}
        if type(notice) is not b.UpdateSubChunkBlocksPacket:
            return {}
        # A batch may contain both layers or multiple reports for one cell.
        # Only an unambiguous ordinary primary member has a single before/after.
        counts = Counter(self._edited_cells(notice))
        return {pos: int(change.runtime_id) for change in notice.blocks_changed.standards
                if counts[pos := _xyz(change.pos)] == 1
                and change.message == b.ActorBlockSyncMessage.MessageId.NONE
                and int(change.entity_unique_id) == 0}

    def _reannounced_primary(self, notice, pos, epoch):
        # Only one ordinary primary-layer notice of the exact known dry
        # state in the current signed receipt. Other notice kinds, older
        # cuts, optional cells, or notices without strict order still stop.
        if (type(notice) is not self.protocol.binding.UpdateBlockPacket or int(notice.layer) != 0
                or pos not in self._watched_owners or pos not in self._registered_owners
                or pos in self._dirty_fringe or not self._definite_frames
                or self._reply is None or self._reply_epoch is None or epoch <= self._reply_epoch
                or self._query is None or pos not in self._query.owners
                or not self._same_original_life()):
            return False
        runtime = int(notice.runtime_id)
        if vanilla_block_state(runtime, hashed=True) is None:
            return False
        known = self._level_dependencies.get(pos)
        if known is not None:
            return epoch > known.epoch and runtime == known.primary
        if self._reply_rows is None:
            try:
                self._reply_rows = self._query.decode(self.protocol, self._reply)
            except (TypeError, ValueError):
                return False
        return _dry_primary(self._reply_rows.get(pos), _dry_states()) == runtime

    def _same_level_dependency(self, pos, runtime, epoch):
        proven = self._level_dependencies.get(pos)
        if (proven is None or runtime == proven.primary or epoch <= proven.epoch
                or pos in self._dirty_fringe
                or pos not in self._watched_owners or pos not in self._registered_owners
                or not self._definite_frames or not self._same_original_life()
                or not _equivalent_stock_floor(proven.primary)
                or not _equivalent_stock_floor(runtime)):
            return False
        self._level_dependencies[pos] = replace(proven, primary=runtime, epoch=epoch)
        return True

    def _terrain_notice_at(self, notice, pos):
        # Only copy typed metadata for the cell that already stopped the run.
        b = self.protocol.binding
        layer = reported = None
        if type(notice) in (b.UpdateBlockPacket, b.UpdateBlockSyncedPacket):
            layer, reported = int(notice.layer), int(notice.runtime_id)
        elif type(notice) is b.UpdateSubChunkBlocksPacket:
            changes = (notice.blocks_changed.standards, notice.blocks_changed.extras)
            for i, entries in enumerate(changes):
                if (match := next((e for e in entries if _xyz(e.pos) == pos), None)) is not None:
                    layer, reported = i, int(match.runtime_id)
                    break
        previous = self._level_dependencies.get(pos) if layer == 0 else None
        return pos, type(notice).__name__, layer, reported, None if previous is None else previous.primary

    def _terrain_result(self):
        if self._terrain_notice is None:
            return None
        pos, kind, layer, reported, before = self._terrain_notice
        # Earlier disjoint cuts may no longer be retained. Do not consult
        # the mutable world cache or retain additional original messages.
        if (before is None and layer in (0, 1) and self._query is not None
                and pos in self._query.owners and self._reply is not None):
            try:
                row = self._query.decode(self.protocol, self._reply).get(pos)
                if row is not None:
                    before = row[layer]
            except (TypeError, ValueError):
                pass

        def state(runtime):
            known = None if runtime is None else vanilla_block_state(runtime, hashed=True)
            return None if known is None else BlockState(
                runtime, known.name, _vanilla_state_properties(known.name, runtime, hashed=True))

        return NavigationTerrainUpdate(pos, kind, layer, state(before), state(reported))

    def _navigation_result(self):
        status = "stopped" if self._reason == "navigation_stopped" else "unknown"
        terminal = self._last_definite_frame
        predicted = (terminal.position if self._reason == "effect_unobserved"
                     and terminal is not None and not (terminal.effort or terminal.jump_edge)
                     and terminal.delta == (0., 0., 0.) else None)
        return NavigationResult(status, self._definite_frames, reason=self._reason,
                                predicted_end_position=predicted,
                                predicted_waypoints=self._predicted_waypoints if predicted is not None else (),
                                terrain_update=self._terrain_result(), plan_failure=self._plan_failure)

    def _observe_owner_change(self, pos):
        if pos in self._watched_owners:
            self._invalidate("terrain_cell_changed")
        elif pos in self._registered_owners:
            # Exclude an optional row edited after its request entered the
            # link, including edits before the reply or a later promotion.
            self._dirty_fringe.add(pos)

    def _promote_stage(self, index, route, rows):
        needed = self._plan.stage_dependencies(index, route)
        self._promote_owners(needed, rows)
        # Only staged level movement has this cumulative proof. Keep the
        # actual chosen roles separate from already watched base-only cells.
        stage = self._plan.stages[index]
        if self._query is not stage.query or self._reply_epoch is None:
            return
        support = {(x, y-1, z) for x,y,z in route.cells}
        body = {(x, y+dy, z) for x,y,z in route.cells for dy in (0,1)}
        if index + 1 < len(self._plan.stages):
            frontier = self._plan._frontier_roles(index)
            support.update(frontier.support)
            body.update(frontier.body)
        for pos in needed & self._level_dependencies.keys():
            if pos in body:
                self._level_dependencies.pop(pos)
            else:
                role = "support" if pos in support else "halo"
                self._level_dependencies[pos] = replace(self._level_dependencies[pos], role=role)
        for pos in (needed | stage.required_owners) & stage.query.owners & self._watched_owners:
            row = rows.get(pos)
            if (pos in body or pos in self._dirty_fringe or row is None or row[1] is not None
                    or not _equivalent_stock_floor(row[0])):
                continue
            role = "support" if pos in support else "halo" if pos in needed else "base-only"
            self._level_dependencies[pos] = _LevelDependency(row[0], self._reply_epoch, role)

    def _remember_nonlevel_floor(self, stage, route, reply):
        # The ordinary height planner proves every phase without the
        # material-specific level crossings or sand support fallbacks.
        phases = tuple(_route_phases(route))
        body = frozenset().union(*(phase.body for phase in phases))
        support = frozenset().union(*(phase.support for phase in phases))
        owners = frozenset().union(*(phase.owners for phase in phases))
        self._remember_single_floor(stage, reply, owners, body, support)

    def _remember_single_floor(self, stage, reply, owners, body, support, *, base_only=False):
        if (self._query is not stage.query or self._reply is not reply
                or self._reply_epoch is None or not self._current()
                or not self.packets._navigation_boundary_clear()):
            return
        try:
            rows = stage.query.decode(self.protocol, reply)
        except (TypeError, ValueError):
            # A valid plan may not have needed every optional row.
            return
        eligible = (stage.required_owners - owners if base_only else owners | stage.required_owners)
        eligible &= stage.query.owners & self._registered_owners & self._watched_owners
        for pos in eligible - body - self._dirty_fringe:
            row = rows.get(pos)
            if row is None or row[1] is not None or not _equivalent_stock_floor(row[0]):
                continue
            role = "support" if pos in support else "halo" if pos in owners else "base-only"
            self._level_dependencies[pos] = _LevelDependency(row[0], self._reply_epoch, role)

    def _promote_owners(self, needed, rows):
        # Synchronous promotion against the original reader's current view.
        if not self._current() or not self.packets._navigation_boundary_clear():
            raise PermissionError("frontier promotion authority lost")
        if not needed <= self._registered_owners or not needed <= rows.keys() or needed & self._dirty_fringe:
            raise NoDryRoute("frontier_geometry_unproven")
        self._watched_owners.update(needed)

    def _append_read_cut(self, query, required, *, backing_only=False):
        # The cut declares owners, not a future movement endpoint. Actual
        # registration/epoch fencing still happens only at link entry.
        oldkeys = {key for cut in self._read_cuts for key in cut.query.keys}
        owners = set().union(*(cut.query.owners for cut in self._read_cuts))
        if (type(query) is not SectionQuery or not required <= query.owners
                or not oldkeys.isdisjoint(query.keys)
                or len(owners | query.owners) > 4096 or len(self._read_cuts) >= 5):
            raise NoDryRoute("frontier_scope_unavailable")
        self._read_cuts.append(_ReadCut(query, required, backing_only))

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
        index = len(self._reads)
        if index >= len(self._read_cuts) or query is not self._read_cuts[index].query:
            raise NoDryRoute("frontier_scope_unavailable")
        self._query = query
        self._reply = None
        self._reply_epoch = None
        self._reply_rows = None
        self._request_epoch = None
        if not index:
            await self._wait(lambda: self.controls.current() and self.publication.allows(query))
        elif not self.publication.allows(query):
            raise NoDryRoute("frontier_terrain_unavailable")
        await self._wait_boundary()
        if index and not self.publication.allows(query):
            raise NoDryRoute("frontier_terrain_unavailable")
        # Link guard records this exact original ingress fence only at entry.
        await self._write(query.packet(self.protocol))
        await self._wait(lambda: self._reply is not None)
        return self._reply

    async def _finish_backing(self, first, needed, *, max_frames, work_budget):
        lower = isinstance(needed, NeedLowerHeight)
        upper = isinstance(needed, NeedUpperHeight)
        reason_prefix = "upper_height" if upper else "lower_height" if lower else "sand_backing"
        scope_reason = reason_prefix + "_scope_unavailable"
        time_reason = reason_prefix + "_time_budget"
        if (self._plan.stages or self._dynamic or self._definite_frames
                or len(self._reads) != 1 or self._backing_source is not None
                or not self._current() or not self.packets._navigation_boundary_clear()
                or first is not self._reply or not self.publication.allows(needed.read.query)):
            raise NoDryRoute(scope_reason)
        remaining_ns = int((self._deadline - asyncio.get_running_loop().time()) * 1_000_000_000)
        if needed.read.frame_count * TICK_PERIOD_NS > remaining_ns:
            raise NoDryMotion(time_reason)
        first_query, first_epoch = self._reads[0]
        if (first_query is not self._query or first_epoch != self._request_epoch
                or not self.controls.current()):
            raise NoDryRoute(scope_reason)
        first_rows = first_query.decode(self.protocol, first)
        clean = {pos: row for pos, row in first_rows.items() if pos not in self._dirty_fringe}
        # Keep the exact observed roles and known prefix of every pending
        # sand chain watched while the lower observation is in flight.
        self._promote_owners(needed.read.known, clean)
        self._backing_source = first_query, first_epoch, first
        self._append_read_cut(needed.read.query, frozenset(), backing_only=True)
        reply = await self._read_stage(needed.read.query)
        await self._wait_boundary()
        compile_supplemental = (self._plan.compile_upper if upper else
                                self._plan.compile_lower if lower else self._plan.compile_backed)
        route, frames, clean = compile_supplemental(
            self.protocol, first, needed.read, reply, max_frames=max_frames,
            dirty=frozenset(self._dirty_fringe & (self._plan.query.owners | needed.read.query.owners)),
            work_budget=work_budget)
        # The additional passive receipt and reproof may have consumed
        # time reserved by the first preflight. Do not begin a program
        # that already cannot fit the original full neutral-ended budget.
        remaining_ns = int((self._deadline - asyncio.get_running_loop().time()) * 1_000_000_000)
        if len(frames) * TICK_PERIOD_NS > remaining_ns:
            raise NoDryMotion(time_reason)
        dependencies = self._plan.single_dependencies(route)
        if upper:
            dependencies |= _route_owners(route)
        self._promote_owners(dependencies, clean)
        self._backing_ready = True
        return route, frames

    async def _submit_frames(self, frames, last_tick, earliest_ns):
        for frame in frames:
            packet = frame.packet(self.protocol, self.movement._tick)
            while True:
                slot = self._input_slot = await self._wait_input_slot(last_tick, earliest_ns)
                last_tick = slot[0]
                try:
                    await self._write(packet)
                except _ExpiredNavigationSlot:
                    # Only this still-unsent frame can select a fresh slot.
                    continue
                finally:
                    self._input_slot = None
                # Definite completion bounds actual link entry from above;
                # keep the same cadence fence across later disjoint reads.
                released = perf_counter_ns()
                self._last_definite_slot = slot[0], released
                earliest_ns = released + TICK_PERIOD_NS
                self._definite_frames += 1
                self._last_definite_frame = frame
                break
            if not self._current():
                break
        return last_tick, earliest_ns

    async def _drive_dynamic(self, opening_cut, goal, ticks, *,
                             adopted_rows=None, work_budget=None, backing_extra=frozenset()):
        """Use the same original reader and typed input owner for each cut."""
        self._dynamic = True
        near = type(goal) is NearXZGoal
        frontier_goal = goal if near else goal.position
        near_finish_extra = getattr(opening_cut, "near_finish_owners", frozenset())
        near_finish_column = getattr(opening_cut, "near_finish_column", None)
        if adopted_rows is None:
            self._append_read_cut(opening_cut.query, opening_cut.required_owners)
            rows = {}
        else:
            rows = adopted_rows
        budget = DryWorkBudget() if work_budget is None else work_budget
        visited = set()
        start = opening_cut.start
        terminal = None
        previous_level = False
        previous_bounded_descent = False
        history = ()
        last_tick = None
        earliest_ns = 0
        while self._current():
            if adopted_rows is not None:
                # The exact opening receipt and its registered owners already
                # belong to this action. Do not request that signed group again.
                index = len(self._reads) - 1
                query = opening_cut.query
                adopted_rows = None
            else:
                index = len(self._reads)
                query = self._read_cuts[index].query
                reply = await self._read_stage(query)
                rows.update(query.decode(self.protocol, reply))
            await self._wait_boundary()
            observed = {pos: row for pos, row in rows.items() if pos not in self._dirty_fringe}
            all_clean = ({pos: row for pos, row in observed.items() if pos not in near_finish_extra}
                         if near_finish_extra else observed)
            higher = getattr(opening_cut, "higher_owners", frozenset()) if index == 0 else frozenset()
            turn = getattr(opening_cut, "turn_owners", frozenset()) if index == 0 else frozenset()
            if turn:
                # Reserved elbow rows enter the normal view only after the
                # first proved cut and its separate current reply.
                all_clean = {pos: row for pos, row in all_clean.items() if pos not in turn}
            higher_rows = all_clean
            if higher:
                all_clean = {pos: row for pos, row in all_clean.items() if pos not in higher}
            clean = {pos: row for pos, row in all_clean.items() if pos not in backing_extra} if backing_extra else all_clean
            remaining = ticks - self._definite_frames
            remaining_ns = int((self._deadline - asyncio.get_running_loop().time()) * 1_000_000_000)
            # The passive next read and pure planning can overlap settling;
            # reserve any remaining fence time before budgeting movement.
            remaining_ns -= max(0, earliest_ns - perf_counter_ns())
            limit = min(_MAX_PROGRAM_FRAMES, remaining, remaining_ns // TICK_PERIOD_NS)
            if limit <= 0:
                raise NoDryMotion("input_budget")
            def finish(*, resume_drop=False, sand_registered=None, resume_double_drop=False):
                view = all_clean if type(sand_registered) is RegisteredHalo else clean
                try:
                    if near:
                        return finish_near_frontier(view, goal, start, self.opening.ready, self.opening.look,
                                                    terminal=terminal, forward_history=history,
                                                    budget=budget, max_frames=limit,
                                                    sand_registered=sand_registered, resume_drop=resume_drop,
                                                    resume_double_drop=resume_double_drop,
                                                    # Only a preceding level cut admits this
                                                    # alternative. A repeated descent keeps its
                                                    # original departure timing contract.
                                                    allow_soft_departure=(resume_drop and previous_level
                                                                          and not resume_double_drop))
                    return finish_frontier(view, frontier_goal, start, self.opening.ready, self.opening.look,
                                           terminal=terminal, forward_history=history,
                                           budget=budget, max_frames=limit, resume_drop=resume_drop,
                                           _same_height=type(sand_registered) is RegisteredHalo,
                                           sand_registered=sand_registered)
                except NoDryMotion as error:
                    _with_plan_failure(error, index, "motion_compile", "candidate_refused")
                    raise

            def frontier(*, resume_drop=False, backing=None):
                return propose_frontier(
                    all_clean if backing is not None else clean, tuple(q for q, _ in self._reads), self.publication.allows,
                    frontier_goal, start, self.opening.ready, self.opening.look,
                    visited=frozenset(visited), budget=budget, remaining_frames=remaining,
                    remaining_ns=remaining_ns, terminal=terminal, forward_history=history,
                    resume_drop=resume_drop, strict_refusal=previous_level or previous_bounded_descent, backing=backing,
                    optional_backing=near_finish_extra | turn | ((backing_extra | higher) if backing is None else frozenset()),
                    higher_rows=higher_rows if higher and backing is None and not resume_drop
                    and not backing_extra and not has_registered_halo_candidate(clean, start[1]) else None)

            def finish_initial_near():
                # A complete, predeclared regional endpoint can finish the
                # original opening. Its extra owners are never available to
                # the incumbent frontier, backing, or subsequent cuts.
                if (not near or index != 0 or terminal is not None or not near_finish_extra
                        or near_finish_column is None or not budget.remaining or not self._current()
                        or not goal._contains_column(near_finish_column)):
                    return None
                target = (near_finish_column[0], start[1], near_finish_column[1])
                scope = standing_box(start, target).owners
                if (not near_finish_extra <= scope <= query.owners & observed.keys()
                        or scope & (higher | backing_extra)):
                    return None
                view = {pos: observed[pos] for pos in scope}
                try:
                    budget.spend()
                    if fit_standing(target, target, view) is not TerrainFit.CLEAR:
                        return None
                    candidate = finish_frontier(view, near_finish_column, start,
                        self.opening.ready, self.opening.look, terminal=None, forward_history=(),
                        budget=budget, max_frames=limit, _same_height=True)
                    if (candidate is not None and candidate.dependencies & near_finish_extra
                            and candidate.dependencies <= scope):
                        return candidate
                except (NoDryRoute, NoDryMotion):
                    # The previously charged incumbent proposal, if any,
                    # still owns its original disjoint continuation proof.
                    return None
                return None

            def finish_initial_height(height):
                # Reuse a complete ordinary endpoint in this original read,
                # after an existing valid single-rise continuation. Never
                # borrow backing, shoulder, or higher-only owner rows.
                if (not near or type(opening_cut) is not InitialFrontier or index != 0
                        or terminal is not None or backing_extra or not budget.remaining
                        or not self._current() or not self.publication.allows(query)
                        or not self.packets._navigation_boundary_clear()):
                    return None
                scope = query.owners - query.opening_fringe - higher - near_finish_extra
                if not scope <= clean.keys():
                    return None
                view = {pos: clean[pos] for pos in scope}
                if (fit_standing(start, start, view) is not TerrainFit.CLEAR
                        or has_registered_halo_candidate(clean, start[1])):
                    return None
                time_left_ns = int((self._deadline-asyncio.get_running_loop().time())*1_000_000_000)
                frame_limit = min(limit, time_left_ns//TICK_PERIOD_NS)
                if frame_limit <= 0:
                    return None
                try:
                    candidate = finish_near_frontier(view, goal, start, self.opening.ready,
                        self.opening.look, terminal=None, forward_history=(), budget=budget,
                        max_frames=frame_limit, goal_height=height)
                except (NoDryRoute, NoDryMotion):
                    # A failed optional finish cannot revoke the original
                    # already proved continuation.
                    return None
                if candidate is not None and candidate.dependencies <= scope:
                    available_ns = int((self._deadline-asyncio.get_running_loop().time())*1_000_000_000)
                    if len(candidate.frames)*TICK_PERIOD_NS <= available_ns:
                        return candidate
                return None

            double_drop = False
            bounded_descent_proposed = False
            repeated_descent_finish = False
            near_finish_selected = False
            ordinary_proposal = False
            local = finish()
            if (local is None and near and index == 0 and terminal is None
                    and self._current() and not (query.owners - near_finish_extra) & self._dirty_fringe
                    and any(pos[1] == start[1] - 1 and row[0] == _SAND
                            for pos, row in clean.items())):
                # This original, already registered cut can finish a regional
                # action. No backing read or later sand handoff is authorized.
                local = finish(sand_registered=query.owners - near_finish_extra)
            if local is None:
                try:
                    try:
                        proposal = frontier()
                    except NoDryRoute as error:
                        failure = getattr(error, "plan_failure", None)
                        if (str(error) != "frontier_geometry_unproven" or failure is None
                                or failure.phase != "frontier_search"):
                            raise
                        local = finish_initial_near()
                        if local is None:
                            raise
                    else:
                        local = finish_initial_near()
                        ordinary_proposal = local is None
                    near_finish_selected = local is not None
                except NoDryRoute as error:
                    # The existing level finish and frontier always take
                    # priority. Only a complete preceding level program
                    # and a geometry refusal admit a lower-only search.
                    last_cut = (len(self._reads) >= 5 and remaining > 1 and remaining_ns > 0
                                and budget.remaining > 0 and str(error) == "frontier_budget")
                    double_geometry = False
                    level_geometry = (getattr(error, "plan_failure", None) is None
                                      or error.plan_failure.phase != "motion_compile")
                    if (previous_level and terminal is not None and self._current()
                            and start[1] > -63
                            and (str(error) == "frontier_geometry_unproven" or last_cut)):
                        try:
                            local = finish(resume_drop=True)
                            if local is None:
                                if last_cut:
                                    raise error
                                proposal = frontier(resume_drop=True)
                                bounded_descent_proposed = True
                        except NoDryRoute as lower_error:
                            error = lower_error
                        else:
                            error = None
                        double_geometry = (error is not None and near and start[1] > -62
                            and level_geometry and str(error) == "frontier_geometry_unproven"
                            and (getattr(error, "plan_failure", None) is None
                                 or error.plan_failure.phase != "motion_compile"))
                    if (error is not None and previous_bounded_descent and near
                            and terminal is not None and self._current() and budget.remaining
                            and start[1] > -63 and not query.owners & self._dirty_fringe
                            and not backing_extra and level_geometry
                            and (last_cut or str(error) == "frontier_geometry_unproven")):
                        # A proved single-drop handoff may finish locally in
                        # another observed single descent, not propose a cut.
                        local = finish(resume_drop=True)
                        if local is not None:
                            repeated_descent_finish = True
                            error = None
                    if error is not None:
                        # An additional horizontal proof may use only the
                        # already registered, current rows and original budget.
                        if str(error) != "frontier_geometry_unproven" or not self._current():
                            raise error
                        if has_registered_halo_candidate(clean, start[1]):
                            backing = RegisteredHalo.from_owners(frozenset(self._registered_owners))
                            try:
                                local = finish(sand_registered=backing)
                                if local is None:
                                    proposal = frontier(backing=backing)
                            except NoDryRoute as halo_error:
                                error = halo_error
                            else:
                                error = None
                        below = (start[0], start[1]-1, start[2])
                        if (error is not None and double_geometry and self._current()
                                and budget.remaining and clean.get(below) != (_SAND, None)
                                and str(error) == "frontier_geometry_unproven"
                                and (getattr(error, "plan_failure", None) is None
                                     or error.plan_failure.phase != "motion_compile")):
                            # Only a local finish in these same registered rows
                            # may compose the second ordinary descent. Never use
                            # it to propose another read or cut.
                            local = finish(resume_drop=True, resume_double_drop=True)
                            if local is not None:
                                double_drop = True
                                error = None
                        # Sand may support feet only from its own completely
                        # observed ordinary chain, never from a gravel halo.
                        if error is not None:
                            if (not near or str(error) != "frontier_geometry_unproven"
                                    or not self._current() or clean.get(below) != (_SAND, None)):
                                raise error
                            backing = RegisteredHalo.from_owners(
                                frozenset(self._registered_owners), ordinary_sand_support=True)
                            local = finish(sand_registered=backing)
                            if local is None:
                                proposal = frontier(backing=backing)
            if local is None:
                route, frames, needed = proposal.route, proposal.frames, proposal.dependencies
                next_start = route.cells[-1]
                following = tuple(a + b for a, b in zip(next_start, proposal.outward, strict=True))
                required = (proposal.next_required or
                            standing_box(next_start, following).owners & proposal.next_query.owners)
                distance = lambda cell: _goal_progress(frontier_goal, cell)
                if (route.cells[0] != start or next_start in visited
                        or not 0 < distance(next_start) < distance(start)
                        or not required or not self.publication.allows(proposal.next_query)
                        or len(frames) >= remaining):
                    raise NoDryRoute("frontier_scope_unavailable")
                if (ordinary_proposal and near and index == 0 and terminal is None
                        and not route.sand_dependencies and not backing_extra
                        and tuple(b[1]-a[1] for a,b in zip(route.cells, route.cells[1:])
                                  if a[1]!=b[1]) == (1,)):
                    local = finish_initial_height(start[1]+1)
                if local is None:
                    self._append_read_cut(proposal.next_query, required)
            if local is not None:
                route, frames, needed = local.route, local.frames, local.dependencies
                if route.cells[0] != start or _goal_progress(frontier_goal, route.cells[-1]) != 0:
                    raise NoDryRoute("frontier_geometry_unproven")
            changes = []
            if terminal is not None:
                changes = [(i, b[1] - a[1]) for i, (a, b) in enumerate(zip(route.cells, route.cells[1:]))
                           if a[1] != b[1]]
                if changes:
                    drops = [i for i, _ in route.proved_drop_runouts]
                    expected_drops = 2 if double_drop and local is not None else 1
                    if (not (previous_level or (repeated_descent_finish and previous_bounded_descent
                                                 and local is not None))
                            or len(changes) != expected_drops
                            or any(dy != -1 for _, dy in changes)
                            or drops != [i for i, _ in changes] or not _route_owners(route) <= needed):
                        raise NoDryRoute("frontier_drop_unavailable")
            self._promote_owners(needed, observed if near_finish_selected else higher_rows)
            if last_tick is None:
                last_tick = self.session.clock.get_tick()
            last_tick, earliest_ns = await self._submit_frames(frames, last_tick, earliest_ns)
            if not self._current():
                break
            if local is not None:
                return
            terminal = frames[-1]
            if terminal.effort or terminal.jump_edge or terminal.delta != (0., 0., 0.):
                raise NoDryMotion("frontier_handoff_unavailable")
            # _submit_frames returns the last definite completion plus one
            # tick. Keep one original clock, allow the next passive read now,
            # but defer every next-cut input until the settling lower bound.
            earliest_ns += _DYNAMIC_SETTLE_NS - TICK_PERIOD_NS
            history = forward_tail(history, frames)
            previous_level = all(cell[1] == start[1] for cell in route.cells)
            previous_bounded_descent = (
                bounded_descent_proposed and not route.sand_dependencies and not backing_extra
                and len(changes) == 1 and changes[0][1] == -1
                and [i for i, _ in route.proved_drop_runouts] == [changes[0][0]]
                and _route_owners(route) <= needed)
            visited.add(start)
            start = next_start
            self._handoff = terminal, self._definite_frames

    async def _drive_waypoints(self, plan, ticks):
        self._dynamic = True
        self._append_read_cut(plan.query, standing_box(plan.start, plan.start).owners)
        reply = await self._read_stage(plan.query)
        await self._wait_boundary()
        rows = {pos: row for pos, row in plan.query.decode(self.protocol, reply).items()
                if pos not in self._dirty_fringe}
        available_ns = int((self._deadline - asyncio.get_running_loop().time()) * 1_000_000_000)
        # One initial clock slot and three extra ticks per neutral handoff.
        available_frames = available_ns // TICK_PERIOD_NS - 1 - 3 * (len(plan.goals) - 1)
        legs = plan.compile(rows, max_frames=min(ticks, available_frames))
        self._predicted_waypoints = await submit_dry_waypoint_legs(self, legs, rows)

    async def navigate(self, goal, *, ticks: int, timeout: float, ordered=False) -> NavigationResult:
        if self._used:
            return NavigationResult("unknown", 0, reason="owned_navigation_retired")
        if (type(ticks) is not int or not 4 < ticks < 2**64
                or not ordered and type(goal) not in (XZGoal, FootGoal, NearXZGoal)):
            return NavigationResult("unknown", 0, reason="owned_navigation_options_unsupported")
        waypoint_plan = None
        if ordered:
            if ticks > _MAX_PROGRAM_FRAMES or self.opening is None:
                return NavigationResult("unknown", 0, reason="owned_navigation_options_unsupported")
            try:
                waypoint_plan = DryWaypointPlan.from_opening(self.opening.ready, self.opening.look, goal)
            except ValueError as error:
                return NavigationResult("unknown", 0, reason=str(error))
        frontier_goal = None if ordered else goal if type(goal) is NearXZGoal else goal.position
        early_plan = None
        opening_cut = None
        # The caller's total budget may exceed a single program's limit.
        # Preserve representable ordinary/axial plans before trying the
        # dynamic frontier family, which still requires an XZ/region goal.
        if ticks > _MAX_PROGRAM_FRAMES:
            if self.opening is not None:
                try:
                    early_plan = DryActionPlan.from_opening(self.opening.ready, self.opening.look, goal)
                except ValueError as error:
                    if type(goal) is NearXZGoal and str(error) == "near_goal_stance_unobserved":
                        return NavigationResult("unknown", 0, reason=str(error))
                    if type(goal) in (XZGoal, NearXZGoal):
                        try:
                            opening_cut = initial_frontier(self.opening.ready, self.opening.look, frontier_goal)
                        except ValueError:
                            pass
            if early_plan is None and opening_cut is None:
                return NavigationResult("unknown", 0, reason="owned_navigation_options_unsupported")
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("navigation timeout must be positive and finite")
        self._used = True
        self._task = asyncio.current_task()
        self._action_done.clear()
        context = _navigation_context.set(self)
        self._deadline = asyncio.get_running_loop().time() + timeout
        acquired = False
        try:
            async with asyncio.timeout(timeout):
                await self._interruptible_wait(self.movement._action_lock.acquire(),
                                               release_on_abort=self.movement._action_lock.release)
                acquired = True
                if not self._current():
                    return self._navigation_result()
                if waypoint_plan is not None:
                    await self._drive_waypoints(waypoint_plan, ticks)
                    if self._reason is None:
                        self._invalidate("effect_unobserved")
                    return self._navigation_result()
                if opening_cut is None:
                    try:
                        self._plan = early_plan or DryActionPlan.from_opening(
                            self.opening.ready, self.opening.look, goal)
                    except ValueError:
                        if type(goal) not in (XZGoal, NearXZGoal):
                            raise
                        opening_cut = initial_frontier(self.opening.ready, self.opening.look, frontier_goal)
                if opening_cut is not None:
                    await self._drive_dynamic(opening_cut, goal, ticks)
                    if self._reason is None:
                        self._invalidate("effect_unobserved")
                    return self._navigation_result()
                stages = self._plan.read_stages
                self._read_cuts.extend(_ReadCut(stage.query, stage.required_owners) for stage in stages)
                rows = {}
                read_replies = []
                expanded_prefix = 0
                work_budget = DryWorkBudget()

                backing_extra = stages[0].backing_extra

                def clean_rows(*, include_backing=False):
                    # Never reintroduce an old palette row during lazy fringe
                    # expansion after a certified current primary update.
                    return {pos: (known.primary, None) if (known := self._level_dependencies.get(pos))
                            is not None else row
                            for pos, row in rows.items() if pos not in self._dirty_fringe
                            and (include_backing or pos not in backing_extra)}

                def opening_backing(stage):
                    # Prove the complete opening, and require actual use of new rows.
                    if (not stage.backing_extra or
                            fit_standing(stage.start, stage.start, clean_rows()) is not TerrainFit.UNKNOWN):
                        return False
                    roles = standing_box(stage.start, stage.start)
                    view = clean_rows(include_backing=True)
                    try:
                        backing = prove_sand_backing(roles, view,
                                                    registered=RegisteredHalo.from_owners(stage.query.owners))
                    except UnprovedSand:
                        return False
                    return (bool(backing.dependencies & stage.backing_extra)
                            and fit_roles(roles, view, _sand_backing=backing) is TerrainFit.CLEAR)

                def expand_rows():
                    # Same immutable original replies, all allowed owners
                    # registered at link entry. Only a failed straight proof
                    # pays to materialize their optional fringe.
                    nonlocal expanded_prefix
                    while expanded_prefix < len(read_replies):
                        read, raw = read_replies[expanded_prefix]
                        if read.base_owners is not None:
                            rows.update(read.query.decode(self.protocol, raw))
                        expanded_prefix += 1
                    return clean_rows()

                terminal = None
                forward_history = ()
                last_tick = None
                earliest_ns = 0
                for index, stage in enumerate(stages):
                    remaining = min(_MAX_PROGRAM_FRAMES, ticks - self._definite_frames)
                    if remaining <= 0:
                        raise NoDryMotion("input_budget")
                    area_final = False
                    reply = await self._read_stage(stage.query)
                    if self._plan.stages:
                        read_replies.append((stage, reply))
                        rows.update(stage.base_query.decode(self.protocol, reply))
                        await self._wait_boundary()
                        near = self._plan.near_goal
                        finish = self._plan.compile_near_stage(
                            clean_rows(), index, terminal, forward_history, max_frames=remaining,
                            work_budget=work_budget, expand_rows=expand_rows) if near is not None else None
                        if finish is not None:
                            route, frames = finish.route, finish.frames
                            if (route.cells[0] != stage.start or not near._contains_column(route.cells[-1][::2])
                                    or any(cell[1] != stage.start[1] for cell in route.cells)
                                    or not frames or frames[-1].effort or frames[-1].jump_edge
                                    or frames[-1].delta != (0., 0., 0.)):
                                raise NoDryRoute("frontier_geometry_unproven")
                            # A final regional sweep does not own the next cold
                            # frontier, and needs only its actual dependencies.
                            self._promote_owners(finish.dependencies, clean_rows())
                            area_final = True
                        else:
                            if near is not None and near._contains_column(stage.end[::2]):
                                raise NoDryRoute("frontier_geometry_unproven")
                            if index + 1 < len(stages) and not self.publication.allows(stages[index + 1].query):
                                raise NoDryRoute("frontier_terrain_unavailable")
                            try:
                                route, frames = self._plan.compile_stage(
                                    clean_rows(), index, terminal, forward_history, max_frames=remaining,
                                    work_budget=work_budget, expand_rows=expand_rows)
                            except NoDryMotion as error:
                                _with_plan_failure(error, index, "motion_compile", "candidate_refused")
                                raise
                            except NoDryRoute as error:
                                # The actual stage is known here, not a block or role.
                                reason = str(error)
                                if (reason in ("frontier_geometry_unproven", "geometry_unproven") and type(goal) is XZGoal
                                        and index == 0 and len(stages) > 1 and stage.fringe_bounds is not None
                                        and not self._definite_frames and self._last_definite_frame is None
                                        and self._handoff is None and self._input_slot is None
                                        and self._expected_packet is None
                                        and self._reads == [(stage.query, self._request_epoch)]
                                        and self._reads[0][0] is stage.query
                                        and self._read_cuts[0].query is stage.query
                                        and self._query is stage.query and self._reply is reply
                                        and self._reply_epoch is not None and self._request_epoch is not None
                                        and self._reply_epoch > self._request_epoch
                                        and len(self._read_cuts) == len(stages)
                                        and self._registered_owners == stage.query.owners
                                        and self._watched_owners == stage.required_owners
                                        and not self._dirty_fringe & stage.ordinary_owners and work_budget.remaining
                                        and rows.keys() >= stage.ordinary_owners
                                        and ((reason == "frontier_geometry_unproven"
                                              and fit_standing(stage.end, stage.end, clean_rows()) is TerrainFit.BLOCKED)
                                             or opening_backing(stage))
                                        and self._current() and self.publication.allows(stage.query)
                                        and self.packets._navigation_boundary_clear()):
                                    # Only the first cut entered the link. The
                                    # remaining fixed declarations have never
                                    # owned terrain or movement; replace them
                                    # with the existing observed frontier flow.
                                    del self._read_cuts[1:]
                                    await self._drive_dynamic(stage, goal, ticks,
                                                              adopted_rows=clean_rows(include_backing=True),
                                                              work_budget=work_budget, backing_extra=backing_extra)
                                    if self._reason is None:
                                        self._invalidate("effect_unobserved")
                                    return self._navigation_result()
                                if reason in ("frontier_geometry_unproven", "geometry_unproven"):
                                    _with_plan_failure(error, index, "frontier_search", "geometry_unproven")
                                elif reason == "ordinary_plan_unavailable":
                                    _with_plan_failure(error, index, "frontier_search", "no_route_in_observed_window")
                                elif reason == "goal_stance_blocked_in_window":
                                    _with_plan_failure(error, index, "frontier_search", "stance_blocked")
                                elif reason == "opening_stance_blocked":
                                    phase = "opening_stance" if index == 0 else "handoff_stance"
                                    _with_plan_failure(error, index, phase, "stance_blocked")
                                raise
                            if index + 1 < len(stages) and len(frames) >= ticks - self._definite_frames:
                                raise NoDryMotion("input_budget")
                            self._promote_stage(index, route, clean_rows())
                    else:
                        if (self._plan.base_owners is not None or self._plan.sand_extra is not None
                                or (type(self._plan) is DryActionPlan and self._plan.corridor_query is not None)):
                            await self._wait_boundary()
                        legacy_dirty=frozenset(self._dirty_fringe)
                        if type(self._plan) is DryActionPlan:
                            legacy_dirty &= self._plan.query.owners
                        ordinary_nonlevel = False
                        try:
                            route, frames = self._plan.compile(
                                self.protocol, reply, max_frames=remaining, dirty=legacy_dirty,
                                work_budget=work_budget, allow_adjacent_backing=True, allow_flat_reverse=True)
                            ordinary_nonlevel = (type(self._plan) is DryActionPlan
                                                 and type(route) is DryRoute
                                                 and not route.sand_dependencies
                                                 and any(cell[1] != route.cells[0][1] for cell in route.cells))
                        except NeedSupplementalRead as needed:
                            route, frames = await self._finish_backing(
                                reply, needed, max_frames=remaining, work_budget=work_budget)
                        except NoDryRoute as ordinary_refused:
                            if (type(self._plan) is not DryActionPlan or len(self._reads)!=1
                                    or self._reads[0]!=(stage.query,self._request_epoch)
                                    or self._reply is not reply or not self._current()
                                    or not self.publication.allows(stage.query)
                                    or not self.packets._navigation_boundary_clear()):
                                raise
                            route = None
                            if str(ordinary_refused) == "geometry_unproven" and self._plan.corridor_query is not None:
                                try:
                                    route, frames = self._plan.compile_open_corridor(
                                        self.protocol, reply, max_frames=remaining, dirty=frozenset(self._dirty_fringe),
                                        work_budget=work_budget)
                                    available_ns=int((self._deadline-asyncio.get_running_loop().time())*1_000_000_000)
                                    if len(frames)*TICK_PERIOD_NS>available_ns:
                                        raise NoDryMotion("level_corridor_time_budget")
                                except NoDryRoute as corridor_refused:
                                    if str(corridor_refused) == "planning_budget":
                                        raise ordinary_refused from None
                                except ValueError:
                                    raise ordinary_refused from None
                            if route is None:
                                attempts = getattr(ordinary_refused, "composed_level_attempts", 0)
                                if attempts:
                                    try:
                                        route, frames = self._plan.compile_composed_level(
                                            self.protocol, reply, max_frames=remaining, dirty=legacy_dirty,
                                            work_budget=work_budget, max_attempts=attempts)
                                    except NoDryRoute as composed_refused:
                                        if str(composed_refused) == "planning_budget":
                                            raise ordinary_refused from None
                                    except ValueError:
                                        raise ordinary_refused from None
                                if route is None:
                                    if (self._plan.corridor_query is not None and work_budget.remaining
                                            and str(ordinary_refused) in
                                            ("geometry_unproven", "goal_stance_blocked_in_window")):
                                        try:
                                            route, frames = self._plan.compile_open_corridor(
                                                self.protocol, reply, max_frames=remaining, dirty=frozenset(self._dirty_fringe),
                                                work_budget=work_budget, rise=True)
                                        except NoDryRoute as rise_refused:
                                            if str(rise_refused) == "planning_budget":
                                                raise ordinary_refused from None
                                        except ValueError:
                                            raise ordinary_refused from None
                                    if route is None:
                                        if (str(ordinary_refused) != "geometry_unproven" or not work_budget.remaining
                                                or not self._current() or self._reply is not reply or not self.publication.allows(stage.query)
                                                or not self.packets._navigation_boundary_clear()):
                                            raise ordinary_refused from None
                                        try:
                                            route, frames = self._plan.compile_phase_fallback(
                                                self.protocol, reply, max_frames=remaining, dirty=legacy_dirty,
                                                work_budget=work_budget)
                                        except (NoDryRoute,ValueError):
                                            raise ordinary_refused from None
                                available_ns = int((self._deadline - asyncio.get_running_loop().time()) * 1_000_000_000)
                                if len(frames) * TICK_PERIOD_NS > available_ns:
                                    raise ordinary_refused from None
                        needed = self._plan.single_dependencies(route)
                        if needed:
                            if (not self._current() or not self.packets._navigation_boundary_clear()
                                    or not needed <= self._registered_owners or needed & self._dirty_fringe):
                                raise NoDryRoute("frontier_geometry_unproven")
                            self._watched_owners.update(needed)
                        if ordinary_nonlevel:
                            self._remember_nonlevel_floor(stage, route, reply)
                        elif type(route) is OpenPassageRiseRoute:
                            # The composed route has shape-specific roles. Only
                            # redundant base owners may use the common floor proof.
                            self._remember_single_floor(stage, reply, needed, frozenset(),
                                                        frozenset(), base_only=True)
                    if last_tick is None:
                        last_tick = self.session.clock.get_tick()
                    last_tick, earliest_ns = await self._submit_frames(frames, last_tick, earliest_ns)
                    if not self._current() or area_final:
                        break
                    if index + 1 < len(stages):
                        terminal = frames[-1]
                        if terminal.effort or terminal.jump_edge or terminal.delta != (0., 0., 0.):
                            raise NoDryMotion("frontier_handoff_unavailable")
                        # Keep all earlier read dependencies, timing and exact
                        # definite input history. This cursor is only a model.
                        forward_history = forward_tail(forward_history, frames)
                        self._handoff = terminal, self._definite_frames
                if (self._reason is None and type(self._plan) is DryActionPlan
                        and self._plan.near_goal is None
                        and type(route) is DryRoute and len(stages) == len(self._reads) == 1):
                    # An optional certificate never alters the navigation
                    # result or its original signed request/input tape.
                    try:
                        observed = self._plan.query.decode(self.protocol, reply)
                        clean = {pos: row for pos, row in observed.items() if pos not in self._dirty_fringe}
                        self._prediction = level_placement_origin(route, frames, clean)
                    except ValueError:
                        pass
                if self._reason is None:
                    self._invalidate("effect_unobserved")
        except asyncio.CancelledError:
            self._invalidate("navigation_cancelled")
            raise
        except TimeoutError:
            self._invalidate("navigation_timeout")
        except (ValueError, PermissionError, ConnectionError) as error:
            if self._reason is None and (self._dynamic or self._plan is not None and self._plan.stages):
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
