"""Original column and edit observations for one stock Overworld action."""

import asyncio

from bedrock_protocol import DecodeError

from ._navigation_opening import OriginalOpening
from ._navigation_sections import SectionQuery, UnusableSectionReply
from ._navigation_terrain import dry_sand, sand_foundations, sand_shadow, signed_section

_MIN_Y, _MAX_Y = -4, 20


def _xyz(pos):
    return int(pos.x), int(pos.y), int(pos.z)


class _ProjectedOwners(dict):
    def __init__(self, cut, rows, low, high):
        super().__init__(rows)
        self.cut,self.low,self.high=cut,low,high
        self.extra=set()

    def get(self, pos, default=None):
        if pos in self:
            return super().get(pos,default)
        cut=self.cut
        if (cut._projector is None or not self.low<=pos[1]<=self.high
                or pos in cut._projection_dirty or len(cut.owners)+len(self.extra)>=4096):
            return default
        row=cut._projector(pos)
        if row is None:
            return default
        self[pos]=row
        self.extra.add(pos)
        return row


class TerrainCut:
    def __init__(self, source, queries, wire, sand_start, detour_owners, project_detour=False,
                 *, collect_clearance=False, rolling_projection=False):
        self._source = source
        self.queries = queries
        self.keys = frozenset(key for query in queries for key in query.keys)
        self.owners = frozenset(pos for query in queries for pos in query.owners)-detour_owners
        # A fringe edit rules out that owner's use in a detour, not the
        # original narrow action. The chosen detour promotes its cut.
        self._detour_owners = set(detour_owners)
        self._wire = wire
        self._park_fringe = None
        self._project = project_detour
        self._projector = None
        self._rolling_projectors = {} if rolling_projection else None
        self._projection_dirty = set()
        self.clearance_actor_rows = {} if collect_clearance else None
        self._actor_dirty = set()
        self._actor_watch = frozenset()
        self._sand_start = sand_start
        # Observe prospective dependencies from request entry; edits here
        # only poison that proof, not the normal owner cut.
        self._sand_shadow = sand_shadow(self.owners, self.keys, sand_start[1]) if sand_start is not None else frozenset()
        self._sand_dirty = set()
        self.sand_floors = None
        self.ready = asyncio.Event()
        self.rows_and_proof = None
        self.reason: str | None = None

    def current(self) -> bool:
        return self.reason is None and self._source._pending is self and not self._source._closed

    def take(self, current):
        if self.rows_and_proof is None or not self.current():
            raise ValueError(self.reason or "terrain_cut_unavailable")
        rows, proof = self.rows_and_proof
        self._wire.admit_terrain(proof, current)
        self.rows_and_proof = None
        self.ready.clear()
        return rows

    async def add_cold(self, query: SectionQuery, opening: OriginalOpening, *, opening_tail=False,
                       deadline=None, rolling_terminal=None, lower_support=False):
        if lower_support:
            if rolling_terminal is None or self._rolling_projectors is None or not query.center_at_key:
                raise ValueError("unsupported_lower_support_scope")
            (x,y,z), = query.keys
            if (x,y+1,z) not in self._rolling_projectors:
                raise ValueError("unsupported_lower_support_scope")
        if (opening_tail and rolling_terminal is not None
                or not self.current() or not self.keys.isdisjoint(query.keys)
                or any(query.center == prior.center for prior in self.queries)
                or len(self.owners) + len(query.owners) > 4096):
            raise ValueError("unsupported_resume_scope")
        if rolling_terminal is None:
            await self._source.wait_announced((query,), opening, retained=self)
        elif not self._source._can_request(query):
            raise ValueError("frontier_terrain_unavailable")
        p = self._source._packets.protocol
        request = query.packet(p)
        encoded = p.encode(request)
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        if opening_tail:
            self._wire.resolve_opening_tail(encoded, use=True)
            self._detour_owners.clear()
        elif rolling_terminal is not None:
            self._wire.register_rolling_cold(encoded, rolling_terminal, supplemental=lower_support)
        else:
            self._wire.register_cold(encoded)
        self.queries += (query,)
        self.keys |= frozenset(query.keys)
        self.owners |= query.owners
        await self._source._packets.send(request, _navigation_wire=self._wire)
        await self.ready.wait()
        return self.take(self._wire.terrain_current)

    def _changed_owner(self, pos):
        if pos in self.owners:
            self._invalidate("terrain_cell_changed")
        elif self._park_fringe and pos in self._park_fringe:
            # Safe for the active sweep, but the broader rows can no longer park.
            self._park_fringe = frozenset()
        elif pos in self._sand_shadow:
            self._sand_dirty.add(pos)
        else:
            self._detour_owners.discard(pos)
        # Optional owners are not part of the old route. Remember their edits
        # until planning has selected and promoted an exact same-reply cut.
        if self._project and pos not in self.owners and signed_section(pos) in self.keys:
            if len(self._projection_dirty)==4096 and pos not in self._projection_dirty:
                self.release_projection()
            else:
                self._projection_dirty.add(pos)

    def _changed_actor(self, pos):
        if self._actor_watch:
            if pos is None or pos in self._actor_watch:
                self._invalidate("terrain_cell_changed")
        elif pos is None:
            self.clearance_actor_rows=None
        elif signed_section(pos) in self.keys:
            if len(self._actor_dirty)==4096 and pos not in self._actor_dirty:
                self.clearance_actor_rows=None
            else:
                self._actor_dirty.add(pos)

    def watch_clearance(self, rows, selected):
        # Actor observations are prospective until an exact tape relies
        # on them. Ordinary paths have no actor-based ownership changes.
        if self.clearance_actor_rows is None or selected & self._actor_dirty:
            self._invalidate("terrain_cell_changed")
            return False
        self.promote_projection(rows,selected=selected)
        self._actor_watch=selected
        return True

    def retain_projector(self, lookup, keys):
        if self._rolling_projectors is None:
            self._projector=lookup
        else:
            self._rolling_projectors.update(dict.fromkeys(keys,lookup))
            self._projector=self._project_rolling

    def _project_rolling(self, pos):
        lookup=self._rolling_projectors.get(signed_section(pos))
        return None if lookup is None else lookup(pos)

    def projected_frontier(self, rows):
        if not self.current() or not self._rolling_projectors:
            raise ValueError("projected_terrain_unavailable")
        xs,ys,zs=zip(*self.keys,strict=True)
        return (_ProjectedOwners(self,rows,min(ys)*16,max(ys)*16+15),
                (min(xs)*16,min(zs)*16,max(xs)*16+15,max(zs)*16+15))

    def projected_detour(self, rows):
        if not self.current() or self._projector is None or self.sand_floors is not None:
            return None
        xs,_,zs=zip(*self.keys,strict=True)
        ys=[cell[1] for cell in self.owners]
        return (_ProjectedOwners(self,rows,min(ys),max(ys)),
                (min(xs)*16,min(zs)*16,max(xs)*16+15,max(zs)*16+15))

    def promote_projection(self, rows, *, selected=None):
        extra=rows.extra if selected is None else selected-self.owners
        if (not self.current() or not self._project or rows.cut is not self
                or not extra<=rows.extra or extra & self._projection_dirty
                or selected is not None and not selected<=rows.keys()):
            raise ValueError("projected_terrain_unavailable")
        self.owners |= extra
        return {pos:row for pos,row in rows.items() if pos in self.owners}

    def watch_motion(self, owners, *, may_park=False):
        # Narrow only with proof from the sole admitted reply.
        wire = self._wire
        if (self.current() and not wire.retired and wire.next_tick == 1 and not wire.in_flight
                and wire.request_cut is None and wire.read_count == len(self.queries) == 1
                and self.rows_and_proof is None and self._park_fringe is None
                and owners and owners < self.owners):
            if may_park:
                self._park_fringe = self.owners - owners
            self.owners = owners

    def restore_park_watch(self) -> bool:
        # Restore the broad snapshot in the same turn as wire.park; it
        # cannot be recreated from old rows after any original fringe edit.
        if not self.current() or self._park_fringe == frozenset():
            return False
        if self._park_fringe is not None:
            self.owners |= self._park_fringe
            self._park_fringe = None
        return True

    def release_projection(self):
        self._project=False
        self._projector=None
        if self._rolling_projectors is not None:
            self._rolling_projectors.clear()
        self._projection_dirty.clear()
        self._actor_dirty.clear()

    def detour_rows(self, rows):
        return {pos:row for pos,row in rows.items() if pos in self.owners or pos in self._detour_owners}

    def watch_detour(self, required=None):
        chosen = self._detour_owners if required is None else self._detour_owners & required
        self.owners |= chosen
        self._detour_owners.difference_update(chosen)

    def _sand_extra(self, rows):
        x,y,z=self._sand_start
        return self._sand_shadow if dry_sand(rows.get((x,y-1,z))) else frozenset()

    def _seal_sand(self, rows, base):
        x,y,z=self._sand_start
        sandy = dry_sand(rows.get((x,y-1,z)))
        if sandy:
            floors, deps = sand_foundations(rows, base, self._sand_dirty, y)
            if (x,y-1,z) in floors:
                self.sand_floors = floors
                self.owners |= deps
        self._sand_shadow = frozenset()
        self._sand_dirty.clear()
        return {pos:row for pos,row in rows.items() if pos in base} if sandy else rows

    def _invalidate(self, reason: str):
        if self.reason is None:
            self.reason = reason
            self.ready.set()
            self._source._changed.set()


class LiveTerrain:
    """Watch the same login and PLAY reader; do not promote replay or cache."""

    def __init__(self, packets):
        if packets.protocol.number != 2225:
            raise ValueError("unsupported live terrain protocol")
        self._packets = packets
        self._bounds = None
        self._columns: dict[tuple[int, int], int] = {}
        self._changed = asyncio.Event()
        self._pending: TerrainCut | None = None
        self._closed: str | None = None
        self._opening: OriginalOpening | None = None
        self._playing = False
        self._early_motion: set[int] = set()

    def observe_join(self, raw):
        """Caller provides only original reads from the initial JOIN loop."""
        if not self._playing and self._opening is None:
            self._observe(raw, playing=False)

    def observe_play(self, raw):
        if self._packets._original_play_order(raw) is not None:
            self._playing = True
            self._observe(raw, playing=True)

    async def wait_announced(self, queries: tuple[SectionQuery, ...], opening: OriginalOpening,
                             *, retained: TerrainCut | None = None):
        self._bind(opening)
        while True:
            if self._closed:
                raise ValueError(self._closed)
            if retained is not None and not retained.current():
                raise ValueError(retained.reason or "terrain_cut_unavailable")
            if all(self._can_request(query) for query in queries):
                return
            self._changed.clear()
            await self._changed.wait()

    def begin(self, queries: tuple[SectionQuery, ...], opening: OriginalOpening, wire, *,
              sand_start=None, detour_owners=frozenset(), project_detour=False,
              collect_clearance=False, rolling_projection=False) -> TerrainCut:
        self._bind(opening)
        keys = [key for query in queries for key in query.keys]
        p = self._packets.protocol
        if (not 1 <= len(queries) <= 2 or len(keys) != len(set(keys))
                or sum(len(query.owners) for query in queries) > 4096
                # Optional rows may belong to the first original reply only.
                or detour_owners and (sand_start is not None or not detour_owners<queries[0].owners)
                or project_detour and len(queries)!=1
                or collect_clearance and (not project_detour or detour_owners)
                or rolling_projection and (not project_detour or collect_clearance or detour_owners)
                or self._closed or not all(self._can_request(query) for query in queries)
                or self._pending is not None or wire.packets is not self._packets or wire.request_cut is not None
                or wire.task is not asyncio.current_task() or wire.reader is not self._packets._reader_task
                or tuple(p.encode(query.packet(p)) for query in queries) != wire.active_requests):
            raise ValueError("terrain_scope_unavailable")
        self._pending = TerrainCut(self, queries, wire, sand_start if len(queries)==1 else None,
                                   detour_owners, project_detour,
                                   collect_clearance=collect_clearance,rolling_projection=rolling_projection)
        return self._pending

    def _bind(self, opening: OriginalOpening):
        if (not isinstance(opening, OriginalOpening) or opening.packets is not self._packets
                or (self._opening is not None and opening is not self._opening)):
            raise ValueError("navigation_life_changed")
        self._opening = opening
        if opening.runtime_id in self._early_motion or 0 in self._early_motion:
            self.close("navigation_pose_changed")
        self._early_motion.clear()

    def close(self, reason: str = "play_reader_ended"):
        if self._closed is None:
            self._closed = reason
            if self._pending is not None:
                self._pending._invalidate(reason)
            self._changed.set()

    def _published(self, x, z) -> bool:
        box = self._bounds
        return box is not None and box[0] <= x <= box[1] and box[2] <= z <= box[3]

    def _can_request(self, query: SectionQuery) -> bool:
        return all(self._published(x, z) and _MIN_Y <= y < self._columns.get((x, z), _MIN_Y)
                   for x, y, z in query.keys)

    def _observe(self, raw, *, playing):
        if self._closed:
            return
        p = self._packets.protocol
        b = p.binding
        kind = raw.packet_id
        if (kind in (b.ChangeDimensionPacket.ID, b.DisconnectPacket.ID, b.DeathInfoPacket.ID)
                or playing and kind in (b.CorrectPlayerMovePredictionPacket.ID,
                                      b.ServerPlayerPostMovePositionPacket.ID)):
            self.close("navigation_prediction_corrected" if kind == b.CorrectPlayerMovePredictionPacket.ID
                       else "navigation_pose_changed" if kind == b.ServerPlayerPostMovePositionPacket.ID
                       else "navigation_life_changed")
            return
        cut = self._pending
        actor_events = ((b.BlockActorDataPacket.ID, b.BlockEventPacket.ID)
                        if (playing and cut is not None and not cut._wire.retired
                            and cut.clearance_actor_rows is not None) else ())
        interest = (b.NetworkChunkPublisherUpdatePacket.ID, b.LevelChunkPacket.ID, b.DimensionDataPacket.ID)
        if playing:
            interest += (b.RespawnPacket.ID, b.SubChunkPacket.ID, b.UpdateBlockPacket.ID,
                         b.UpdateBlockSyncedPacket.ID, b.UpdateSubChunkBlocksPacket.ID,
                         b.MovePlayerPacket.ID, b.MoveActorAbsolutePacket.ID,
                         b.MoveActorDeltaPacket.ID, b.SetActorMotionPacket.ID) + actor_events
        if kind not in interest:
            return
        # Before the request no block delta can overwrite its later snapshot.
        active = (cut is not None and cut.current()
                  and (cut._wire.request_cut is not None or cut._wire.read_count))
        if kind in (b.SubChunkPacket.ID, b.UpdateBlockPacket.ID, b.UpdateBlockSyncedPacket.ID,
                    b.UpdateSubChunkBlocksPacket.ID) + actor_events and not active:
            return
        try:
            packet = p.decode(raw)
            if raw.header != kind or p.encode(packet) != raw:
                raise ValueError("noncanonical terrain observation")
            if kind == b.NetworkChunkPublisherUpdatePacket.ID:
                x, _, z = _xyz(packet.position)
                r = int(packet.radius)
                self._bounds = ((x-r) >> 4, (x+r) >> 4, (z-r) >> 4, (z+r) >> 4)
                self._columns = {key: stop for key, stop in self._columns.items() if self._published(*key)}
                if cut is not None and not all(self._can_request(q) for q in cut.queries):
                    cut._invalidate("terrain_publication_lost")
                self._changed.set()
            elif kind == b.LevelChunkPacket.ID:
                self._observe_column(packet)
            elif kind == b.DimensionDataPacket.ID:
                if any(int(d.dimension_type) == 0 and (d.min_y, d.height_range) != (-64, 384)
                       for d in packet.dimension_definitions.values()):
                    self.close("terrain_height_unsupported")
            elif kind == b.RespawnPacket.ID:
                self._pose_changed(int(packet.runtime_id))
            elif kind == b.MovePlayerPacket.ID:
                self._pose_changed(int(packet.player_id))
            elif kind in (b.MoveActorAbsolutePacket.ID, b.MoveActorDeltaPacket.ID):
                self._pose_changed(int(packet.move_data.runtime_id))
            elif kind == b.SetActorMotionPacket.ID:
                if any((packet.motion.x, packet.motion.y, packet.motion.z)):
                    self._pose_changed(int(packet.runtime_id))
            elif kind == b.SubChunkPacket.ID:
                self._observe_reply(cut, packet, raw)
            elif kind in actor_events:
                cut._changed_actor(_xyz(packet.pos))
            elif kind == b.UpdateSubChunkBlocksPacket.ID:
                layers = (packet.blocks_changed.standards, packet.blocks_changed.extras)
                for change in (change for layer in layers for change in layer):
                    cut._changed_owner(_xyz(change.pos))
                    if cut.reason is not None:
                        break
            else:
                cut._changed_owner(_xyz(packet.pos))
        except (DecodeError, TypeError, ValueError):
            if kind in actor_events:
                cut._changed_actor(None)
            else:
                self.close("terrain_observation_invalid")

    def _pose_changed(self, runtime: int):
        opening = self._opening
        if opening is None:
            self._early_motion.add(runtime)
            if len(self._early_motion) > 32:
                self.close("original_stance_unavailable")
        elif runtime in (0, opening.runtime_id):
            self.close("navigation_pose_changed")

    def _observe_column(self, packet):
        if int(packet.dimension_id) != 0 or packet.is_client_biome_update:
            return
        column = int(packet.pos.x), int(packet.pos.z)
        if self._bounds is not None and not self._published(*column):
            return
        cut = self._pending
        if cut is not None and any((x, z) == column for x, _, z in cut.keys):
            cut._invalidate("terrain_column_replaced")
        limit = packet.client_request_sub_chunk_limit
        if (not packet.cache_enabled and packet.sub_chunks_count == 0
                and limit is not None and -1 <= int(limit) <= _MAX_Y - _MIN_Y):
            self._columns[column] = _MAX_Y if limit == -1 else _MIN_Y + int(limit)
            if len(self._columns) > 4096:
                self.close("terrain_publication_budget")
        else:
            self._columns.pop(column, None)
        self._changed.set()

    def _observe_reply(self, cut, packet, raw):
        if int(packet.dimension_type) != 0:
            return
        x, y, z = center = _xyz(packet.center_pos)
        keys = {(x+d.x, y+d.y, z+d.z) for e in packet.sub_chunk_data for d in (e.sub_chunk_pos_offset,)}
        index = cut._wire.read_count
        if any(center==previous.center or not keys.isdisjoint(previous.keys)
               for previous in cut.queries[:index]):
            cut._invalidate("terrain_receipt_replaced")
            return
        if index==len(cut.queries) or cut._wire.request_cut is None:
            return
        query = cut.queries[index]
        if center != query.center and keys.isdisjoint(query.keys):
            return
        proof = self._packets._original_play_proof(raw)
        if proof is None or proof.ingress <= cut._wire.request_cut:
            return
        if cut.rows_and_proof is not None:
            cut._invalidate("terrain_receipt_replaced")
            return
        try:
            take_sand = index==0 and cut._sand_start is not None
            actors = cut.clearance_actor_rows
            rows = query.decode(self._packets.protocol, raw, extend=cut._sand_extra if take_sand else None,
                                retain_projector=(lambda lookup:cut.retain_projector(lookup,query.keys))
                                if cut._project else None,
                                retain_inline_actor=actors.__setitem__ if actors is not None else None)
            if take_sand:
                rows = cut._seal_sand(rows, query.owners)
        except UnusableSectionReply:
            cut._invalidate("terrain_reply_mismatch")
            return
        cut.rows_and_proof = rows, proof
        cut.ready.set()
