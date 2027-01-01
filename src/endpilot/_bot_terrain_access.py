"""Terrain Access for the joined player."""

import asyncio
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from math import isfinite
from typing import Literal

from bedrock_protocol import nbt

from .beds import BedObservation, PlayerRespawnPoint, _BedEvent
from .block_data import BlockCollisionBoxes
from .block_raycast import BlockRaycastResult, _screen_ray_rotation
from .block_location import _cell
from .blocks import (
    BlockChange, BlockEntityUpdate, BlockMatch, BlockObservation, BlockSearchResult, BlockState, BlockStateObservation,
    BlockUpdate, ColumnCoverage, ColumnCoverageEvent, ColumnCoverageInvalidated, DimensionBounds,
)
from .game_hp_estimate import (
    TntDamageEstimate, _estimate_sourceless_explosion_damage, _estimate_tnt_base_damage, _estimate_tnt_damage,
)
from .movement import (
    Movement,
)
from ._navigation_edits import _EditedBlockView
from ._navigation_goals import BlockPlacementGoal, _standing_placement_ray, _water_crossing_span
from .signs import SignEditor, SignObservation, SignSide
from .terrain_storage import TerrainColumnSnapshot, _validate_column


from ._bot_features import joined
from ._bot_scope import _scope_subscription

class TerrainAccess:
    async def wait_for_block_update(
        self, position: tuple[int, int, int], *, layer: int = 0, timeout: float = 15
    ) -> BlockUpdate:
        return await joined(self._live.blocks).wait_for_update(position, layer=layer, timeout=timeout)

    def observed_block(
        self, position: tuple[int, int, int], *, layer: int = 0
    ) -> BlockObservation | None:
        """Last server-supplied block, or None until that position is known."""
        return joined(self._live.blocks).observed_block(position, layer=layer)

    async def observe_blocks(
        self, positions: Iterable[tuple[int, int, int]], *, layer: int = 0, timeout: float = 15,
    ) -> tuple[BlockObservation | None, ...]:
        """Read cells together, requesting missing sections once as they become available.

        Preserve input order and duplicates. Timeout returns the latest snapshot
        with None for missing observations. Zero timeout reads only the cache.
        A cache hit does not prove a recent change or an action's outcome.
        """
        if type(layer) is not int or layer not in (0, 1):
            raise ValueError("layer must be 0 or 1")
        if type(timeout) not in (int, float) or not isfinite(timeout) or timeout < 0:
            raise ValueError("timeout must be finite and nonnegative")
        cells = tuple(_cell(position) for position in positions)
        blocks = joined(self._live.blocks)
        epoch = blocks._terrain_epoch

        def snapshot():
            if (self._live.blocks is not blocks or blocks._closed or self.session_end is not None
                    or blocks.packets._reader_end_result()[0]):
                raise ConnectionError("session ended while observing blocks")
            if blocks._terrain_epoch != epoch or blocks.movement._changing_dimension:
                raise ColumnCoverageInvalidated("dimension_changed")
            return tuple(blocks.observed_block(cell, layer=layer) for cell in cells)

        values = snapshot()
        if not timeout or None not in values:
            return values
        changed = asyncio.Event()
        requested = set()
        revision = blocks._navigation_revision

        def received(_):
            # A LevelChunk announcement can make a section requestable before
            # the first coverage event. Sparse updates can resolve single cells.
            if blocks._navigation_revision != revision or blocks._terrain_epoch != epoch or blocks._closed:
                changed.set()

        with ExitStack() as listeners:
            listeners.callback(blocks.packets.subscribe_raw(received))
            listeners.callback(blocks.packets.subscribe_reader_end(lambda _: changed.set()))
            listeners.callback(self.subscribe_session_end(lambda _: changed.set()))
            limit = asyncio.timeout(timeout)
            try:
                async with limit:
                    while None in values:
                        changed.clear()
                        revision = blocks._navigation_revision
                        for cell, value in zip(cells, values, strict=True):
                            if value is not None:
                                continue
                            section = tuple(axis >> 4 for axis in cell)
                            if section in requested:
                                continue
                            column = blocks._requestable_column(cell)
                            if column is None or section[1] in column.pending:
                                continue
                            requested.add(section)
                            await blocks.request_sub_chunk(cell)
                            if changed.is_set():
                                break
                        await changed.wait()
                        values = snapshot()
            except TimeoutError:
                if not limit.expired():
                    raise
                return snapshot()
        return values

    def placement_ray(self, goal: BlockPlacementGoal) -> BlockRaycastResult:
        """Preview a full cube from the current input origin, without moving.

        A hit identifies the support face. Unknown means incomplete observations.
        This assumes standing dimensions and does not check inventory or other actors.
        """
        if not isinstance(goal, BlockPlacementGoal):
            raise TypeError("expected a BlockPlacementGoal")
        return _standing_placement_ray(goal, joined(self._live.blocks))

    def observed_placement_support(self, position: tuple[int, int, int]) -> bool | None:
        """Check an ordinary standing click against cached support geometry.

        Excludes known window-opening supports. None means missing evidence.
        A candidate still needs a clear destination, reach and an observed result.
        """
        cell = _cell(position, label="placement support")
        blocks = self._live.blocks
        if blocks is None or self.session_end is not None or blocks.movement._changing_dimension:
            return None
        return blocks._placement_support(cell)

    def observed_dry_stance(self, position: tuple[int, int, int]) -> bool | None:
        """Classify a centered, dry full-support candidate from cached geometry.

        Known harmless vegetation can occupy the feet cell. Unknown geometry
        is not air. This sends no packets and proves neither the actual player
        pose nor a route to the candidate.
        """
        x, y, z = _cell(position, label="standing position")
        blocks = self._live.blocks
        if blocks is None or self.session_end is not None:
            return None
        cell = (x, y, z)
        center = (x + .5, float(y), z + .5)
        proofs = (
            blocks._dry_full_support((x, y - 1, z)),
            blocks.terrain.flat_stance(cell, allow_vegetation=True),
            blocks.terrain.level_walk_clearance(center, center),
        )
        return False if False in proofs else True if all(p is True for p in proofs) else None

    def observed_dry_exits(
        self, position: tuple[int, int, int], *, placement: tuple[tuple[int, int, int], str] | None = None,
    ) -> tuple[tuple[int, int, int], ...] | None:
        """List confirmed level and uphill steps from a centered dry stance.

        Optionally model a full cube at (cell, block name) without changing
        observations. None means the source or projection is unavailable.
        Missing neighbors are omitted. This does not prove placement, actual
        launch readiness or a complete path.
        """
        source = _cell(position, label="standing position")
        blocks = self._live.blocks
        if blocks is None or self.session_end is not None or blocks.movement._changing_dimension:
            return None
        if placement is not None:
            cell, name = placement
            if not isinstance(name, str) or not name:
                raise ValueError("expected a block name")
            blocks = _EditedBlockView.with_support(blocks, _cell(cell, label="placement"), name)
            if blocks is None:
                return None
        return blocks._dry_exits(source)

    def observed_wading_crossing(
        self, source: tuple[int, int, int], landing: tuple[int, int, int],
    ) -> bool | None:
        """Check a wading route between two foot cells.

        Dry banks can be level with at most one turn. A shallow water
        start needs a straight lane to a bank one block higher.

        True identifies the observed wading shape. False means invalid or
        incompatible geometry or an unsupported palette. None means more
        terrain evidence is needed or the terrain session is unavailable.
        No packets are sent. This does not establish pose, air, or route budget.
        """
        source = _cell(source, label="source bank")
        landing = _cell(landing, label="landing bank")
        blocks = self._live.blocks
        if blocks is None or self.session_end is not None or blocks.movement._changing_dimension:
            return None
        if landing[1] == source[1] + 1:
            shore = blocks.terrain.wading_exit(source, landing)
            return None if shore is None else shore is not False
        span = _water_crossing_span(source, landing)
        if span is None:
            return False
        if landing[0] != source[0] and landing[2] != source[2]:
            shore = blocks.terrain.bent_water_crossing(source, landing)
        else:
            dx, dz = (landing[0] - source[0]) // span, (landing[2] - source[2]) // span
            shore = blocks.terrain.wading_water_crossing(source, dx, dz, span, stop_at_unknown_surface=True)
        return None if shore is None else shore is not False

    def observed_block_name(self, position: tuple[int,int,int], *, layer: int=0) -> str | None:
        """Observed vanilla name without creating a full state or lighting snapshot."""
        return joined(self._live.blocks).observed_block_name(position,layer=layer)

    def observed_block_state(
        self, position: tuple[int, int, int], *, layer: int = 0,
    ) -> BlockStateObservation | None:
        """Return the cached vanilla state snapshot, or None if it cannot be resolved."""
        return joined(self._live.blocks).observed_block_state(position, layer=layer)

    def block_state_by_id(self, runtime_id: int) -> BlockState | None:
        """Resolve a vanilla runtime ID using the current joined session's palette."""
        blocks = self._live.blocks
        if blocks is None or self._session_end_state is None or self.session_end is not None:
            return None
        return blocks.block_state_by_id(runtime_id)

    def block_light(self, position: tuple[int, int, int]) -> int | None:
        """Calculate settled block light at a supported observed cell in the current dimension."""
        blocks = self._live.blocks
        if blocks is None or self._session_end_state is None or self.session_end is not None:
            return None
        return blocks.block_light(position)

    def sky_light(self, position: tuple[int, int, int]) -> int | None:
        """Calculate structural sky light from observed terrain on a clear-noon scale."""
        blocks = self._live.blocks
        if blocks is None or self._session_end_state is None or self.session_end is not None:
            return None
        return blocks.sky_light(position)

    async def terrain_column(self, column: tuple[int, int]) -> TerrainColumnSnapshot | None:
        """Read current and stored block layers for a column in the active dimension.

        Requires terrain_storage on this join. Waits for already observed
        terrain to commit and sends no packets. A dimension change or ended
        session during the read invalidates the query.
        """
        _validate_column(column)
        blocks, writer = self._live.blocks, self._live.terrain_writer
        if blocks is None or writer is None:
            raise RuntimeError("terrain_column requires a joined session with terrain storage")
        dimension, epoch = blocks.dimension_id, blocks._terrain_epoch

        def require_current_world() -> None:
            if self._live.blocks is not blocks or blocks._closed or self.session_end is not None:
                raise ConnectionError("terrain session ended during the column query")
            if blocks.dimension_id != dimension or blocks._terrain_epoch != epoch:
                raise ColumnCoverageInvalidated("dimension_changed")

        require_current_world()
        await writer.wait_for_query()
        require_current_world()
        stored = await writer.storage._load(column, writer.protocol, dimension)
        require_current_world()
        return TerrainColumnSnapshot._create(
            column, writer.storage.world_key, writer.protocol, dimension, blocks._current_terrain_column(column), stored,
        )

    def observed_block_collision_boxes(
        self, position: tuple[int, int, int], *, layer: int = 0,
    ) -> BlockCollisionBoxes | None:
        """Read the cached layer's immutable block-local collision boxes without sending packets.

        Each box is (minX, minY, minZ, maxX, maxY, maxZ) and may extend outside
        the block. Return () for known empty geometry or None when unknown.
        """
        if self._live.blocks is None or self.session_end is not None:
            return None
        return self._live.blocks.observed_block_collision_boxes(position, layer=layer)

    def observed_block_entity(self, position: tuple[int, int, int]) -> nbt.CompoundTag | None:
        """Return an independent copy of the latest observed block entity NBT.

        Return None when the position has no current block entity observation.
        """
        return joined(self._live.blocks).observed_block_entity(position)

    @_scope_subscription
    def subscribe_block_entity_updates(
        self, callback: Callable[[BlockEntityUpdate], None], *,
        position: tuple[int, int, int] | None = None, dimension_id: int | None = None,
    ) -> Callable[[], None]:
        """Observe future direct server block entity updates after the cache is updated.

        The synchronous callback receives its own mutable NBT copy. Filters are
        optional. The returned function stops delivery, as does session end.
        """
        return joined(self._live.blocks).subscribe_block_entity_updates(callback, position=position, dimension_id=dimension_id)

    @property
    def dimension_bounds(self) -> DimensionBounds | None:
        """Read the current terrain's effective block Y range without sending packets."""
        if self._live.blocks is None or self.session_end is not None:
            return None
        return self._live.blocks.dimension_bounds

    def observed_biome(self, position: tuple[int, int, int]) -> int | None:
        """Read the latest observed numeric biome ID at this block position.

        Return None when the current dimension has no observation for it.
        This cache query sends no packets.
        """
        return joined(self._live.blocks).observed_biome(position)

    def find_blocks(
        self, names: str | int | Iterable[str] | Iterable[int] | None = None, *,
        radius: int = 16, limit: int | None = None,
        predicate: Callable[[BlockMatch], bool | None] | None = None,
        center: tuple[float, float, float] | None = None,
    ) -> BlockSearchResult:
        """Search cached primary-layer blocks in the current dimension.

        Each coordinate of center is floored to a block coordinate. Omit center
        to use the player's current predicted feet.

        Pass a name, a Bedrock session runtime ID, an iterable of names, or an
        iterable of IDs. Bare names use the minecraft namespace. Hash sessions
        accept signed 32-bit representations of their IDs. Omit names to test
        every observed block with the predicate. ID and predicate-only matches
        can have name=None.

        The radius includes its boundary. Results are filtered before sorting by
        squared distance, X, Y and Z and applying limit. Completeness requires enough
        cached information to evaluate the selector throughout the sphere. A predicate
        result of None omits that match and makes complete false. This query sends no packets.
        """
        return joined(self._live.blocks).find_blocks(names, radius=radius, limit=limit, predicate=predicate, center=center)

    def find_block(
        self, names: str | int | Iterable[str] | Iterable[int] | None = None, *, radius: int = 16,
        predicate: Callable[[BlockMatch], bool | None] | None = None,
        center: tuple[float, float, float] | None = None,
    ) -> BlockSearchResult:
        """Run find_blocks with limit=1 and the same completeness rules."""
        return self.find_blocks(names, radius=radius, limit=1, predicate=predicate, center=center)

    def find_block_vein(
        self, position: tuple[int, int, int], *, max_blocks: int = 100,
        max_distance: int = 16, flood_radius: int = 1,
    ) -> BlockSearchResult:
        """Find the observed primary-layer vein of the seed's vanilla block name.

        Traverse breadth-first from the seed, considering neighbors in
        lexicographic (X, Y, Z) order. The Chebyshev flood radius and seed-relative
        Manhattan distance are inclusive. Known air and coordinates outside the
        dimension's known height yield a complete empty result. An unresolved
        seed, unknown reachable neighbors, or omitted matches make the result
        incomplete. This cache query sends no packets.
        """
        return joined(self._live.blocks).find_block_vein(
            position, max_blocks=max_blocks, max_distance=max_distance, flood_radius=flood_radius,
        )

    def _own_view_pose(
        self, movement: Movement, source: Literal["input", "head"],
    ) -> tuple[tuple[float, float, float] | None, tuple[float, float]] | None:
        if source == "input":
            return movement.raycast_pose
        if source != "head":
            raise ValueError("source must be 'input' or 'head'")
        state = self._live.player_state
        if state is None or state.abilities.flying is not False:
            return None
        return movement._entity_cursor_pose()

    def raycast_block(
        self, *, max_distance: float = 5.0, source: Literal["input", "head"] = "input",
    ) -> BlockRaycastResult:
        """Trace the current eye and input facing through cached primary block outlines.

        A hit provides the first surface, Bedrock face, local click point and distance.
        A missing pose or insufficient local shape data yields unknown.
        Use source="head" for the observed head of a grounded standing or sneaking player.
        The maximum distance must be finite and nonnegative.
        """
        blocks = self._live.blocks
        joined(blocks)
        return blocks._raycast_public_view(self._own_view_pose(blocks.movement, source), max_distance)

    def raycast_mining_screen(
        self, screen_x: float, screen_y: float, *, vertical_fov: float, aspect_ratio: float,
    ) -> BlockRaycastResult:
        """Select a block at a normalized point in the application's perspective view.

        Coordinates run from the top-left (0, 0) to bottom-right (1, 1).
        Supply the application camera's vertical field of view in degrees and
        viewport width/height ratio. It must share the current input eye and
        facing. This read-only query uses the active touch pick range and first
        visible outline, without changing aim or submitting an action. A hit
        selects a block, not proof it can be mined or that it was broken.
        Actual actions still use the normal aiming and mining APIs.
        """
        blocks = self._live.blocks
        joined(blocks)
        eye, rotation = blocks.movement.raycast_pose
        ray = _screen_ray_rotation(rotation, screen_x, screen_y, vertical_fov, aspect_ratio)
        return blocks._raycast_public_view((eye, ray), blocks._pick_range)

    def estimate_sourceless_explosion_damage(
        self, center: tuple[float, float, float], radius: float, *,
        target_runtime_id: int | None = None, raw: bool = False,
    ) -> float | None:
        """Estimate one vanilla Bedrock 2225 script explosion with source omitted.

        Omit the target for the local player. Raw mode uses distance and cached
        terrain exposure and also supports observed standing remote players.
        Standing adult sheep and temperate adult cows and pigs are supported for
        script radii 0.25–2 in the vanilla 1.26.66 Overworld on Normal difficulty.
        Standing iron golems with observed zero absorption are supported for
        raw script radii 0.75–2 under the same world conditions.
        These targets need a trusted standing feet position and the latest reported
        velocity must be consistent with standing.
        The default applies observed local armor under supported conditions.
        Unknown state yields None. The synchronous query sends no packets.
        """
        return _estimate_sourceless_explosion_damage(
            self, center, radius, target_runtime_id=target_runtime_id, raw=raw,
        )

    def estimate_tnt_base_damage(
        self, tnt_runtime_id: int, *, target_runtime_id: int | None = None,
    ) -> TntDamageEstimate | None:
        """Estimate unmitigated damage if the observed TNT exploded now.

        The synchronous query sends no packets. The estimate uses the last observed
        position of the primed TNT, cached terrain, and vanilla strength 4. The
        default target is the local standing player. In the vanilla 1.26.66
        Overworld on Normal difficulty, a visible grounded standing survival
        player, standing adult temperate pig, or standing iron golem can also
        be the target. They require known feet, body and support. Unknown
        required observations return None.
        """
        return _estimate_tnt_base_damage(self, tnt_runtime_id, target_runtime_id=target_runtime_id)

    def estimate_tnt_damage(self, tnt_runtime_id: int) -> float | None:
        """Estimate damage to the local player from a primed TNT's observed position.

        Positive estimates require supported survival state and known ordinary
        equipment on peaceful, easy, normal, or hard difficulty. A confirmed
        target beyond the modeled reach returns 0.0. Unknown required
        observations return None. The synchronous query sends no packets.
        """
        return _estimate_tnt_damage(self, tnt_runtime_id)

    def raycast_player_view(self, runtime_id: int, *, max_distance: float = 5.0) -> BlockRaycastResult:
        """Trace a visible remote player's observed view through cached block outlines.

        A hit gives the first surface in the current dimension. A missing pose or
        insufficient block data yields unknown. This query sends no packets.
        """
        blocks, entities = self._live.blocks, self._live.entities
        joined(blocks, entities)
        return blocks._raycast_public_view(entities.actors.player_view_pose(runtime_id), max_distance)

    def raycast_entity_view(self, runtime_id: int, *, max_distance: float = 5.0) -> BlockRaycastResult:
        """Trace the last observed view of a visible remote player or supported animal.

        On vanilla protocol 2225, adult sheep, cows, pigs, and mooshrooms
        require trusted feet, a grounded movement report, a standing pose,
        and observed default width, height, and scale. The origin follows
        the reported head yaw, and the ray follows the main yaw and pitch.

        The finite, nonnegative distance is a Euclidean length in world blocks.
        The query returns unknown when the pose or cached outlines are
        insufficient and sends no packets.
        """
        blocks, entities = self._live.blocks, self._live.entities
        joined(blocks, entities)
        return blocks._raycast_public_view(entities.actors.entity_view_pose(runtime_id), max_distance)

    def raycast_block_towards(
        self, point: tuple[float, float, float], *, max_distance: float = 5.0,
        source: Literal["input", "head"] = "input",
    ) -> BlockRaycastResult:
        """Read cached outlines along a ray from the current eye toward a world point.

        The point sets the direction from the selected source. The finite,
        nonnegative distance limits the ray. See raycast_block for the sources.
        """
        blocks = self._live.blocks
        joined(blocks)
        pose = self._own_view_pose(blocks.movement, source)
        return blocks._raycast_public_towards(None if pose is None else pose[0], point, max_distance)

    def can_see_block(self, position: tuple[int, int, int], *,
                      source: Literal["input", "head"] = "input") -> bool | None:
        """Check the cached line from the current eye to the center of an observed cell.

        Return True on reaching the cell, False for an earlier blocking outline,
        or None when the required observations are unknown. The target's own
        outline is ignored. This query sends no packets.
        The default uses the input eye. Use source="head" for the observed head
        of a grounded standing or sneaking player.
        """
        position = _cell(position, label="block position")
        if source not in ("input", "head"):
            raise ValueError("source must be 'input' or 'head'")
        blocks = self._live.blocks
        if blocks is None:
            return None
        if source == "input":
            return blocks.can_see_block(position)
        pose = self._own_view_pose(blocks.movement, source)
        return None if pose is None or pose[0] is None else blocks.can_see_block(position, eye=pose[0])

    def column_coverage(self, column: tuple[int, int]) -> ColumnCoverage:
        """Read current coverage for one integer (chunk x, chunk z) without sending a packet."""
        return joined(self._live.blocks).column_coverage(column)

    async def wait_for_column_coverage(
        self, column: tuple[int, int], sections: range, *, timeout: float = 15,
    ) -> ColumnCoverage:
        """Wait for all section Y indices in an ascending range, without requesting them.

        Unload and dimension change raise ColumnCoverageInvalidated, and an ended
        packet stream raises ConnectionError. Cancelling this wait is local to it.
        """
        return await joined(self._live.blocks).wait_for_column_coverage(column, sections, timeout=timeout)

    async def wait_for_terrain_coverage(
        self, columns: Mapping[tuple[int, int], range], *, timeout: float = 15,
    ) -> tuple[ColumnCoverage, ...]:
        """Wait for all selected sections to be cached together in the current dimension.

        Pass a nonempty mapping from integer (chunk x, chunk z) pairs to ascending
        section Y ranges. Return immutable snapshots in mapping order without
        sending requests. Unload and dimension change raise ColumnCoverageInvalidated,
        and an ended packet stream raises ConnectionError.
        """
        return await joined(self._live.blocks).wait_for_terrain_coverage(columns, timeout=timeout)

    @_scope_subscription
    def subscribe_column_coverage(self, callback: Callable[[ColumnCoverageEvent], None]) -> Callable[[], None]:
        """Observe future loaded, coverage growth and unloaded events synchronously."""
        return joined(self._live.blocks).subscribe_column_coverage(callback)

    @_scope_subscription
    def subscribe_block_changes(
        self, callback: Callable[[BlockChange], None], *, dimension_id: int | None = None,
        position: tuple[int, int, int] | None = None, layer: int | None = None,
        on_dimension_leave: Callable[[int, int], None] | None = None,
    ) -> Callable[[], None]:
        """Observe immutable before/after values from sparse updates in packet order.

        With ``on_dimension_leave``, ``position`` is required and the subscription is bound
        to ``dimension_id`` or the current terrain dimension at registration. On leaving that
        dimension, the subscription ends and the callback receives the old and new IDs
        synchronously after the old terrain is cleared.
        """
        if on_dimension_leave is not None and position is None:
            raise ValueError("on_dimension_leave requires a position")
        return joined(self._live.blocks).subscribe_block_changes(
            callback, dimension_id=dimension_id, position=position, layer=layer, on_dimension_leave=on_dimension_leave,
        )

    async def request_sub_chunk(self, position: tuple[int, int, int]) -> None:
        """Ask BDS for the containing section; inspect observed_block afterwards."""
        await joined(self._live.blocks).request_sub_chunk(position)

    def observed_bed(self, position: tuple[int, int, int]) -> BedObservation | None:
        """Read an observed bed half and the occupation reported by its head."""
        return joined(self._live.beds).observed(position)

    @property
    def is_sleeping(self) -> bool | None:
        """Return the sleep flag most recently reported for this player."""
        return joined(self._live.beds).sleeping

    @property
    def sleeping_bed(self) -> tuple[int, int, int] | None:
        """Return the reported bed position while the player is sleeping."""
        return joined(self._live.beds).sleeping_bed

    @property
    def player_respawn_point(self) -> PlayerRespawnPoint | None:
        """Return the latest personal respawn point reported by the server."""
        return joined(self._live.beds).respawn_point

    @_scope_subscription
    def subscribe_bed_events(self, callback: Callable[[_BedEvent], None]) -> Callable[[], None]:
        """Observe future local bed events synchronously in the current session.

        The callback receives "sleep", "wake", or "respawn_point_invalidated"
        after the corresponding server observation updates the local cache.
        The returned function removes this registration.
        """
        return joined(self._live.beds).subscribe(callback)

    async def sleep(self, position: tuple[int, int, int], *, face: int = 1,
                    timeout: float = 15) -> tuple[int, int, int]:
        """Use the observed bed and await this player's confirmed bed position."""
        self._require_inventory_enabled()
        return await joined(self._live.beds).sleep(position, face=face, timeout=timeout)

    async def stop_sleeping(self) -> None:
        """Submit the Leave Bed input."""
        await joined(self._live.beds).stop_sleeping()

    async def wake(self, *, timeout: float = 15) -> None:
        """Leave the observed sleep session and await the server's awake flag."""
        await joined(self._live.beds).wake(timeout=timeout)

    def observed_sign(self, position: tuple[int, int, int]) -> SignObservation | None:
        """Return both sides from an observed sign update, or None if unknown."""
        return joined(self._live.signs).observed(position)

    @property
    def sign_editor(self) -> SignEditor | None:
        """Return the current server-opened sign editor, if one is active."""
        return None if self._live.signs is None else self._live.signs.editor

    async def wait_for_sign_open(
        self, *, position: tuple[int, int, int] | None = None, timeout: float | None = 15,
    ) -> SignEditor:
        """Observe the next matching sign open in this session without sending a packet."""
        return await joined(self._live.signs).wait_for_open(position=position, timeout=timeout)

    async def submit_sign_text(self, editor: SignEditor, text: str) -> None:
        """Submit text to the opened side of this editor, preserving the other side.

        The editor must still be active and both sides and wax status must be
        known. A later server observation confirms the resulting sign text.
        """
        await joined(self._live.signs).submit_text(editor, text)

    async def edit_sign(self, position: tuple[int, int, int], text: str, *, face: int,
                        timeout: float = 15) -> SignSide:
        """Click a known sign and submit the edit to the side opened by the server.

        The returned side describes the submitted write. Confirm the text from a
        subsequent server observation. Both sides of the sign must have been observed.
        """
        self._require_inventory_enabled()
        return await joined(self._live.signs).edit(position, text, face=face, timeout=timeout)
