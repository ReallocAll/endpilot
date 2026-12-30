"""Original PLAY section evidence for calibrated inputs.

A declaration owns no terrain. Only entering the link registers its cells
and fences replies by ingress epoch. Subsequent proofs may promote fringe
cells but cannot revive an invalidated observation.
"""

from collections import Counter
from dataclasses import dataclass

from bedrock_protocol import DecodeError

from ._navigation_plan import NoDryRoute
from ._navigation_sections import SectionQuery, _xyz
from ._navigation_terrain import Cell, _dry_primary, _dry_states, _equivalent_stock_floor
from .block_data import _vanilla_state_properties, vanilla_block_state
from .blocks import BlockState
from .navigation import NavigationTerrainUpdate
from .protocol import RawPacket


@dataclass(slots=True, eq=False)
class _ReadCut:
    """One declared read owns its exact link-entry fence and current receipt."""

    query: SectionQuery
    required_owners: frozenset[Cell]
    backing_only: bool = False
    request_epoch: int | None = None
    frames_before: int = 0
    receipt: tuple[RawPacket, int] | None = None
    rows: dict | None = None

    def received(self, reply: RawPacket | None = None):
        return self.receipt is not None and (reply is None or self.receipt[0] is reply)

    def observes(self, protocol, cell):
        if self.rows is None:
            self.rows = self.query.decode(protocol, self.receipt[0])
        return self.rows.get(cell)

    def forget_reply(self):
        # Old reads still identify replacements and watched section keys.
        self.receipt = self.rows = None


@dataclass(frozen=True, slots=True)
class _LevelDependency:
    # A complete legal prior row without a secondary layer is required
    # before this entry can exist. The epoch is its latest observation.
    primary: int
    epoch: int


class DryTerrain:
    """Publication, admitted reads and their still-valid physical dependencies."""

    def __init__(self, protocol):
        self.protocol = protocol
        self.bounds = None
        self.columns = {}
        self.invalid = False
        self.pending: _ReadCut | None = None
        self._issued: list[_ReadCut] = []
        self._cells: dict[Cell, _LevelDependency | bool | None] = {}
        self._terrain_notice = None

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


    @property
    def count(self):
        return len(self._issued)

    @property
    def current(self):
        return self._issued[-1] if self._issued else None

    @property
    def queries(self):
        return tuple(cut.query for cut in self._issued)

    @property
    def registered(self):
        return self._cells.keys()

    def watches(self, pos):
        return bool(self._cells.get(pos))

    def publication_error(self, raw):
        replaced = self.observe(raw)
        if self.invalid:
            return "terrain_observation_invalid"
        if replaced is not None and any((x, z) == replaced for q in self.queries for x, _, z in q.keys):
            return "terrain_column_replaced"
        if not self.available():
            return "terrain_publication_lost"

    def available(self):
        return (not self.invalid and all(map(self.allows, self.queries))
                and (not self._issued or self.pending is None or self.allows(self.pending.query)))

    def declare(self, query, required, *, backing_only=False):
        if (self.pending is not None or type(query) is not SectionQuery or not required <= query.owners
                or len(self.registered | query.owners) > 4096
                or any(not set(prior.keys).isdisjoint(query.keys) for prior in self.queries)):
            raise NoDryRoute("frontier_scope_unavailable")
        self.pending = _ReadCut(query, required, backing_only)

    def request(self, raw, *, epoch, frames, terminal):
        cut = self.pending
        if (cut is None or not self.allows(cut.query) or raw != self.protocol.encode(cut.query.packet(self.protocol))
                or any(self._cells.get(pos) is False for pos in cut.required_owners)):
            raise PermissionError("terrain request is not the next disjoint registered cut")
        prior = self.current
        if cut.backing_only:
            if self.count != 1 or frames or not prior.received():
                raise PermissionError("backing read has no original opening receipt")
        elif prior is not None and (not prior.received() or frames <= prior.frames_before
                                    or terminal is None or not terminal.neutral):
            raise PermissionError("frontier read has no definite neutral handoff")
        if epoch is None:
            return
        if prior is not None:
            prior.forget_reply()
        cut.request_epoch, cut.frames_before = epoch, frames
        self._issued.append(cut)
        self.pending = None
        for pos in cut.query.owners:
            self._cells[pos] = True if pos in cut.required_owners else None

    def receive(self, packet, raw, epoch):
        if int(packet.dimension_type) != 0:
            return
        center, keys = self._reply_geometry(packet)
        matches = self.matching_reads(packet, epoch, geometry=(center, keys))
        if not matches:
            return
        current = self.current
        if current.backing_only:
            # Vertical reads can share a center but never the exact keys.
            offsets = {_xyz(entry.sub_chunk_pos_offset) for entry in packet.sub_chunk_data}
            query = current.query
            valid = (current in matches and center == query.center and keys == set(query.keys)
                     and offsets == set(query.offsets) and len(packet.sub_chunk_data) == len(query.keys)
                     and all(cut is current or keys.isdisjoint(cut.query.keys) for cut in matches))
        else:
            valid = matches == [current]
        if not valid or current.received():
            return "terrain_receipt_replaced"
        current.receipt = raw, epoch

    def edited(self, packet, epoch, *, moved):
        primary = self._ordinary_primary_members(packet) if moved else {}
        for pos in self.edited_cells(packet):
            if pos not in self._cells:
                continue
            if not self.watches(pos):
                self._cells[pos] = False
                continue
            if moved and (self._reannounced_primary(packet, pos, epoch)
                          or pos in primary and self._same_level_dependency(pos, primary[pos], epoch)):
                continue
            self._terrain_notice = self._terrain_notice_at(packet, pos)
            return "terrain_cell_changed"

    def retire(self):
        self.pending = None
        if self.current is not None:
            self.current.rows = None
        for pos, witness in self._cells.items():
            if isinstance(witness, _LevelDependency):
                self._cells[pos] = True

    @property
    def dirty(self):
        return frozenset(pos for pos, witness in self._cells.items() if witness is False)

    def clean(self, rows, exclude=()):
        view = {}
        for pos, row in rows.items():
            known = self._cells.get(pos)
            if known is not False and pos not in exclude:
                view[pos] = (known.primary, None) if isinstance(known, _LevelDependency) else row
        return view

    def promote(self, needed, rows=None):
        if (rows is not None and not needed <= rows.keys()
                or any(pos not in self._cells or self._cells[pos] is False for pos in needed)):
            raise NoDryRoute("frontier_geometry_unproven")
        for pos in needed:
            if self._cells[pos] is None:
                self._cells[pos] = True

    def remember_floor(self, rows, owners, body):
        cut = self.current
        # Clearance supersedes any earlier floor-only equivalence.
        self._cells.update(dict.fromkeys(owners & body, True))
        for pos in (owners & cut.query.owners) - body:
            row = rows.get(pos)
            if self._cells.get(pos) and row is not None and row[1] is None and _equivalent_stock_floor(row[0]):
                self._cells[pos] = _LevelDependency(row[0], cut.receipt[1])

    @staticmethod
    def _reply_geometry(packet):
        x, y, z = center = _xyz(packet.center_pos)
        keys = {(x + offset.x, y + offset.y, z + offset.z)
                for entry in packet.sub_chunk_data for offset in (entry.sub_chunk_pos_offset,)}
        return center, keys

    def matching_reads(self, packet, epoch, *, geometry=None):
        center, keys = self._reply_geometry(packet) if geometry is None else geometry
        return [cut for cut in self._issued if epoch > cut.request_epoch
                and (center == cut.query.center or not keys.isdisjoint(cut.query.keys))]

    def edited_cells(self, packet):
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
        counts = Counter(self.edited_cells(notice))
        return {pos: int(change.runtime_id) for change in notice.blocks_changed.standards
                if counts[pos := _xyz(change.pos)] == 1
                and change.message == b.ActorBlockSyncMessage.MessageId.NONE
                and int(change.entity_unique_id) == 0}

    def _reannounced_primary(self, notice, pos, epoch):
        # Only one ordinary primary-layer notice of the exact known dry
        # state in the current signed receipt. Other notice kinds, older
        # cuts, optional cells, or notices without strict order still stop.
        cut = self.current
        if (type(notice) is not self.protocol.binding.UpdateBlockPacket or int(notice.layer) != 0
                or not self._cells.get(pos)
                or cut is None or not cut.received() or epoch <= cut.receipt[1] or pos not in cut.query.owners):
            return False
        runtime = int(notice.runtime_id)
        if vanilla_block_state(runtime, hashed=True) is None:
            return False
        known = self._cells.get(pos)
        if isinstance(known, _LevelDependency):
            return epoch > known.epoch and runtime == known.primary
        try:
            return _dry_primary(cut.observes(self.protocol, pos), _dry_states()) == runtime
        except (TypeError, ValueError):
            return False

    def _same_level_dependency(self, pos, runtime, epoch):
        proven = self._cells.get(pos)
        if (not isinstance(proven, _LevelDependency) or runtime == proven.primary or epoch <= proven.epoch
                or not _equivalent_stock_floor(proven.primary)
                or not _equivalent_stock_floor(runtime)):
            return False
        self._cells[pos] = _LevelDependency(runtime, epoch)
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
        previous = self._cells.get(pos) if layer == 0 else None
        return pos, type(notice).__name__, layer, reported, previous.primary if isinstance(previous, _LevelDependency) else None

    def result(self):
        if self._terrain_notice is None:
            return None
        pos, kind, layer, reported, before = self._terrain_notice
        # Earlier disjoint cuts may no longer be retained. Do not consult
        # the mutable world cache or retain additional original messages.
        cut = self.current
        if before is None and layer in (0, 1) and cut is not None and cut.received() and pos in cut.query.owners:
            try:
                row = cut.observes(self.protocol, pos)
                if row is not None:
                    before = row[layer]
            except (TypeError, ValueError):
                pass

        def state(runtime):
            known = None if runtime is None else vanilla_block_state(runtime, hashed=True)
            return None if known is None else BlockState(
                runtime, known.name, _vanilla_state_properties(known.name, runtime, hashed=True))

        return NavigationTerrainUpdate(pos, kind, layer, state(before), state(reported))
