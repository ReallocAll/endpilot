"""A single dry action on the original session's existing typed input lane."""

import asyncio
from asyncio import sleep
from math import isfinite
from time import perf_counter_ns

from bedrock_protocol import DecodeError

from ._navigation_dry_action import DryActionPlan
from ._navigation_opening import OpeningCapture
from .client_clock import TICK_PERIOD_NS, _skip_expired_input_slots
from .navigation import FootGoal, NavigationResult, XZGoal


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


class OwnedDrySession:
    """One selected test action, never a reusable standing pose or a fallback."""

    def __init__(self, session, capture: DryJoinCapture):
        self.session = session
        self.packets = session.packets
        self.protocol = self.packets.protocol
        self.opening = capture.opening.finish()
        self.controls = capture.opening.controls
        self.publication = capture.publication
        self.owner = self.packets._claim_player_input()
        self.packets._install_owned_navigation_guard(self.owner, self._before_link)
        self.reader = None
        self._changed = asyncio.Event()
        self._reason = None
        self._used = False
        self._retired = False
        self._task = None
        self._deadline = None
        self._plan = None
        self._reply = None
        self._request_epoch = None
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

    def close(self):
        self._invalidate("navigation_life_changed")
        self._retire()

    def _retire(self):
        if self._retired:
            return
        self._retired = True
        self.packets._revoke_player_input(self.owner)
        for unsubscribe in self._unsubscribe:
            unsubscribe()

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
        elif self.controls.invalid:
            self._invalidate("navigation_controls_changed")
        elif self.publication.invalid:
            self._invalidate("terrain_observation_invalid")
        elif self._deadline is not None and asyncio.get_running_loop().time() >= self._deadline:
            self._invalidate("navigation_timeout")
        return self._reason is None

    def _before_link(self, packet, raw, owner, *, entering: bool):
        b = self.protocol.binding
        if (owner is not self.owner or asyncio.current_task() is not self._task
                or packet is not self._expected_packet or raw != self._expected_raw
                or self._entered):
            raise PermissionError("unregistered owned navigation write")
        if (not self._current() or not self.controls.current()
                or not self.publication.allows(self._plan.query)):
            raise PermissionError("owned navigation authority lost")
        if not self.packets._navigation_boundary_clear():
            self._invalidate("navigation_reader_not_clear")
            raise PermissionError("unapplied PLAY receipt at navigation handoff")
        if type(packet) is b.SubChunkRequestPacket:
            if self._request_epoch is not None:
                raise PermissionError("terrain request already entered link")
            if entering:
                self._request_epoch = self.packets._ingress_epoch
        elif (type(packet) is not b.PlayerAuthInputPacket or self._reply is None
              or packet.client_tick != self._definite_frames + 1 or self._input_slot is None):
            raise PermissionError("input lacks the current original terrain receipt and slot")
        elif entering:
            clock_tick, deadline_ns, earliest_ns = self._input_slot
            clock = self.session.clock
            now_ns = perf_counter_ns()
            if (clock.get_tick() != clock_tick or clock.deadline_ns != deadline_ns
                    or now_ns < earliest_ns
                    or _skip_expired_input_slots(deadline_ns, now_ns) != deadline_ns):
                # This is provably before link entry; the frame is still unsent.
                raise _ExpiredNavigationSlot
        if entering:
            self._entered = True

    async def _write(self, packet):
        self._expected_packet = packet
        self._expected_raw = self.protocol.encode(packet)
        self._entered = False
        try:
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
        active = self._request_epoch is not None
        query = None if self._plan is None else self._plan.query
        if self.publication.invalid:
            self._invalidate("terrain_observation_invalid")
            return
        if active and query is not None:
            if replaced is not None and any((x, z) == replaced for x, _, z in query.keys):
                self._invalidate("terrain_column_replaced")
                return
            if not self.publication.allows(query):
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
                if epoch <= self._request_epoch or int(packet.dimension_type) != 0:
                    return
                x, y, z = center = _xyz(packet.center_pos)
                keys = {(x + offset.x, y + offset.y, z + offset.z)
                        for entry in packet.sub_chunk_data for offset in (entry.sub_chunk_pos_offset,)}
                if center != query.center and keys.isdisjoint(query.keys):
                    return
                if self._reply is not None:
                    self._invalidate("terrain_receipt_replaced")
                else:
                    self._reply = raw
            elif kind == b.UpdateSubChunkBlocksPacket.ID:
                layers = packet.blocks_changed.standards, packet.blocks_changed.extras
                if any(_xyz(change.pos) in query.owners for layer in layers for change in layer):
                    self._invalidate("terrain_cell_changed")
            elif _xyz(packet.pos) in query.owners:
                self._invalidate("terrain_cell_changed")
        except (DecodeError, TypeError, ValueError):
            self._invalidate("terrain_observation_invalid")

    async def _wait(self, predicate):
        while self._current() and not predicate():
            self._changed.clear()
            await self._changed.wait()
        if not self._current():
            raise PermissionError("owned navigation authority lost")

    async def _wait_boundary(self):
        while self._current() and not self.packets._navigation_boundary_clear():
            await self.packets._wait_navigation_reader_idle()
        if not self._current():
            raise PermissionError("owned navigation authority lost")

    async def _wait_input_slot(self, after_tick: int, earliest_ns: int) -> tuple[int, int, int]:
        clock = self.session.clock
        while self._current():
            if not self.packets._navigation_boundary_clear():
                await self._wait_boundary()
                continue
            tick = clock.get_tick()
            if tick <= after_tick:
                await clock.wait_until_tick(after_tick + 1)
                continue
            deadline_ns = clock.deadline_ns
            now_ns = perf_counter_ns()
            if _skip_expired_input_slots(deadline_ns, now_ns) != deadline_ns:
                after_tick = tick
                continue
            if now_ns < earliest_ns:
                # Wait only the remainder of the current input cadence,
                # then reread the executed slot and its authority.
                await sleep((earliest_ns - now_ns) / 1_000_000_000)
                continue
            return tick, deadline_ns, earliest_ns
        raise PermissionError("owned navigation authority lost")

    async def navigate(self, goal, *, ticks: int, timeout: float) -> NavigationResult:
        if self._used:
            return NavigationResult("unknown", 0, reason="owned_navigation_retired")
        if type(goal) not in (XZGoal, FootGoal) or type(ticks) is not int or not 4 < ticks <= 160:
            return NavigationResult("unknown", 0, reason="owned_navigation_options_unsupported")
        if not isfinite(timeout) or timeout <= 0:
            raise ValueError("navigation timeout must be positive and finite")
        self._used = True
        self._task = asyncio.current_task()
        self._deadline = asyncio.get_running_loop().time() + timeout
        try:
            async with asyncio.timeout(timeout):
                if not self._current():
                    return NavigationResult("unknown", 0, reason=self._reason)
                self._plan = DryActionPlan.from_opening(self.opening.ready, self.opening.look, goal)
                await self._wait(lambda: self.controls.current() and self.publication.allows(self._plan.query))
                await self._wait_boundary()
                # Enter the exact request before any read can be accepted.
                await self._write(self._plan.query.packet(self.protocol))
                await self._wait(lambda: self._reply is not None)
                _, frames = self._plan.compile(self.protocol, self._reply, max_frames=ticks)
                last_tick = self.session.clock.get_tick()
                earliest_ns = 0
                for tick, frame in enumerate(frames, 1):
                    packet = frame.packet(self.protocol, tick)
                    while True:
                        slot = self._input_slot = await self._wait_input_slot(last_tick, earliest_ns)
                        last_tick = slot[0]
                        try:
                            await self._write(packet)
                        except _ExpiredNavigationSlot:
                            # No link entry occurred. Discard the expired slot,
                            # not the still-unsent frame.
                            continue
                        finally:
                            self._input_slot = None
                        # A completed write bounds its actual link entry from
                        # above. Pace from that definite completion, not the
                        # nominal grid deadline, even after a stalled send.
                        earliest_ns = perf_counter_ns() + TICK_PERIOD_NS
                        self._definite_frames += 1
                        break
                    if not self._current():
                        break
                if self._reason is None:
                    self._invalidate("effect_unobserved")
        except asyncio.CancelledError:
            self._invalidate("navigation_cancelled")
            raise
        except TimeoutError:
            self._invalidate("navigation_timeout")
        except (ValueError, PermissionError, ConnectionError) as error:
            self._invalidate(str(error) if not isinstance(error, PermissionError) else "navigation_wire_rejected")
        except _UncertainNavigationWrite:
            # _write records uncertainty without replacing an earlier invalidation.
            pass
        finally:
            self._task = None
            self._retire()
        return NavigationResult("unknown", self._definite_frames, reason=self._reason)
