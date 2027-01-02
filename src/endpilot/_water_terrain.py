"""Observed water columns and the bank geometry required by each crossing."""

from dataclasses import dataclass

from .block_data import _SOURCE_WATER_HASH
from .block_view import _terrain_verdict

_UNSTABLE_WATER_FOOTING = ("minecraft:ice", "minecraft:packed_ice", "minecraft:blue_ice",
                          "minecraft:frosted_ice", "minecraft:slime")


# The entry needs space to start swimming before steering, and the
# outgoing leg needs room to align before the submerged rise.
_TURN_LEG = 8
_ICE_TURN_LEG = 5
_TURN_RADIUS = 2


@dataclass(frozen=True, slots=True)
class _WaterBend:
    corner: tuple[int, int, int]
    incoming: tuple[int, int]
    outgoing: tuple[int, int]
    offset: int

    def fits(self, in_bounds, span):
        x, y, z = self.corner
        return (in_bounds(self.at(span + 1, y))
                and all(in_bounds((x + i, y, z + j)) for i in (-_TURN_RADIUS, _TURN_RADIUS)
                        for j in (-_TURN_RADIUS, _TURN_RADIUS)))

    def at(self, n, height):
        dx, dz = self.incoming if n < self.offset else self.outgoing
        return (self.corner[0] + (n - self.offset) * dx, height,
                self.corner[2] + (n - self.offset) * dz)


@dataclass(frozen=True, slots=True)
class _WadingShore:
    depths: tuple[int, ...]
    deep: int | None
    shoal: int
    length: int = 2
    bend: _WaterBend | None = None

    def entry_air_fits(self, air: int | None) -> bool:
        # The driver follows one continuous deep leg, including any turn.
        # It has no confirmed breathing stop before the exit shelf.
        return air is not None and air >= 80 + 8 * self.depths.count(3)


@dataclass(frozen=True, slots=True)
class _RoofedWaterShore:
    depth: int
    headroom: int


@dataclass(frozen=True, slots=True)
class _OpenWaterShore:
    length: int
    backstop: bool
    shallow_entry: bool

    def bounded(self, landing, dx, dz, in_bounds):
        x, y, z = landing
        available = 0
        for offset in range(self.length):
            if not in_bounds((x + dx * offset, y, z + dz * offset)):
                break
            available += 1
        # An open landing spans the lip and the next supported cell. A
        # blocked landing must keep its actual stopping face in the model.
        if available < (self.length if self.backstop else 2):
            return False
        return _OpenWaterShore(available, self.backstop, self.shallow_entry)


@dataclass(frozen=True, slots=True)
class _SurfaceSwim:
    bend: _WaterBend | None
    span: int
    ice_runout: int = 0
    isolated: bool = False
    dry_to_ice: bool = False
    dry_runout: int = 0

    def axes(self, source, landing):
        if self.bend is not None:
            return self.bend.corner, self.bend.incoming, self.bend.outgoing
        dx, dz = (landing[0] - source[0]) // self.span, (landing[2] - source[2]) // self.span
        return source, (-dz, dx), (dx, dz)


_WaterShore = _SurfaceSwim | _OpenWaterShore | _RoofedWaterShore | _WadingShore


class BendBanks:
    """One search pass can approach the same water strip from many banks."""

    def __init__(self, blocks):
        self.blocks = blocks
        self.scope = None
        self.strips = {}

    def landings(self, graph, source, dx, dz, limit, extent, expired):
        """Propose only the first bank on each side. The graph proves the actual turn."""
        blocks = graph.blocks
        cache = None
        if blocks is self.blocks and blocks._missing_sections is None:
            scope = (blocks.dimension_id, blocks._navigation_revision, blocks._collect_navigation_reads, graph.origin)
            if scope != self.scope:
                self.scope = scope
                self.strips.clear()
            cache = self.strips
        x, y, z = source
        water = blocks.terrain.still_water
        leg = (_ICE_TURN_LEG if limit >= _ICE_TURN_LEG and graph.permits_shallow_arrival()
               and blocks._protocol == 2259 and blocks.terrain.ice_stance(source) else _TURN_LEG)
        for n in range(leg, limit + 1):
            if expired and expired():
                return
            cx, cz = x + n * dx, z + n * dz
            if water((cx, y - 1, cz)) is not True:
                return
            if water((cx, y - 3, cz)) is not True:
                continue
            # The strip runs perpendicular to the entry. Cache just its
            # observed interval and ends, never the clearance or the turn.
            axis = 2 if dx else 0
            key = axis, y, cx if dx else cz
            pos = cz if dx else cx
            strip = cache.get(key) if cache is not None else None
            if strip is None or not strip[0] <= pos <= strip[1]:
                def scan(sign):
                    tx, tz = (0, sign) if dx else (sign, 0)
                    length = extent(tx, tz)
                    for k in range(1, length + 1):
                        cell = cx + k * tx, y - 1, cz + k * tz
                        wet = water(cell)
                        if wet is not True:
                            return pos + sign * (k - 1), None if wet is None else (cell[0], y, cell[2])
                    return pos + sign * length, None

                low, left = scan(-1)
                high, right = scan(1)
                strip = low, high, left, right
                if cache is not None:
                    cache[key] = strip
            for bank in strip[2:]:
                if bank is not None and (span := abs(bank[axis] - pos)) >= leg:
                    yield bank, n + span


class WaterTerrain:
    """Water reads share Terrain's block view and stance clearance checks."""

    def still_water(self, position: tuple[int, int, int]) -> bool | None:
        block = self.world.observed_block(position)
        extra = self.world.air(position, layer=1)
        if extra is False or (block is not None and block.is_air is not None
                              and block.runtime_id != _SOURCE_WATER_HASH):
            return False
        return True if block is not None and block.runtime_id == _SOURCE_WATER_HASH and extra is True else None

    def shallow_footing(self, cell):
        """Still water over a continuous solid floor, with standing headroom."""
        x, y, z = cell
        water = self.still_water(cell)
        if water is not True:
            return water
        return _terrain_verdict((
            self.world._dry_full_support((x, y - 1, z), excluded=_UNSTABLE_WATER_FOOTING),
            self.stance_clearance((x, y + 1, z)),
        ))

    def wading_exit(self, source, landing):
        """A straight shallow bed leading up to a dry bank with a verified stop."""
        dx, dz = landing[0] - source[0], landing[2] - source[2]
        span = abs(dx) + abs(dz)
        if not span or (dx and dz) or landing[1] != source[1] + 1:
            return False
        return self.wading_water_crossing(source, dx // span, dz // span, span, wet_start=True,
                                          stop_at_unknown_surface=True)

    def shallow_targets(self, cell, bounds, directions):
        left, right, near, far = bounds
        x, y, z = cell
        wet = [(dx, dz) for dx, dz in directions
               if self.still_water((x + dx, y - 1, z + dz)) is True]
        for dx, dz in wet:
            if (dx and near <= z <= far) or (dz and left <= x <= right):
                for span in range(2, 9):
                    yield (x + span * dx, y - 1, z + span * dz), span
        if not wet or right - left > 4 or far - near > 4:
            return
        for i in range(left, right + 1):
            for k in range(near, far + 1):
                a, b = abs(i - x), abs(k - z)
                if not (2 <= min(a, b) <= 8 and max(a, b) <= 12):
                    continue
                if (a <= 8 and ((i - x) // a, 0) in wet) or (b <= 8 and (0, (k - z) // b) in wet):
                    yield (i, y - 1, k), a + b

    def shallow_turn(self, source, landing, in_bounds):
        x, y, z = landing
        dx, dz = x - source[0], z - source[2]
        a, b = abs(dx), abs(dz)
        if min(a, b) < 2 or max(a, b) > 12:
            return False
        east, south = (dx // a, 0), (0, dz // b)
        missing = False
        for first, second, n in ((east, south, a), (south, east, b)):
            corner = source[0] + n * first[0], y, source[2] + n * first[1]
            bend = _WaterBend(corner, first, second, n)
            if in_bounds and not in_bounds(bend.at(a + b + 2, y)):
                continue
            entry = self.shallow_arrival(source, corner, in_bounds=in_bounds)
            if not entry:
                missing |= entry is None
                continue
            # The first leg has its own braking strip. Require continuous
            # shallow support and two more braking cells after the turn.
            verdict = _terrain_verdict([self.shallow_footing(bend.at(i, y)) for i in range(n + 1, a + b + 3)])
            if verdict is True:
                return _WadingShore((1,) * (a + b + 2), None, 0, bend=bend)
            missing |= verdict is None
        return None if missing else False

    def shallow_arrival(self, source, landing, *, in_bounds=None) -> _WadingShore | bool | None:
        """Check the return lane, including two more wet cells for braking."""
        x, y, z = landing
        dx, dz = x - source[0], z - source[2]
        span = abs(dx) + abs(dz)
        if self.world._protocol != 2259 or source[1] != y + 1:
            return False
        if dx and dz:
            return self.shallow_turn(source, landing, in_bounds)
        if not 2 <= span <= 8:
            return False
        # The reverse wade proves continuous support under every wet cell
        # as well as clearance, the dry bank and a dry stopping position.
        stop = x + 2 * (dx // span), y, z + 2 * (dz // span)
        if in_bounds is not None and not in_bounds(stop):
            return False
        wet = self.still_water(landing)
        if wet is not True:
            return wet
        return self.wading_exit(stop, source)

    def water_surface_extent(self, source, dx, dz, limit):
        span, _ = self._water_surface_scan(source, dx, dz, limit)
        return span

    def _water_surface_scan(self, source, dx, dz, limit):
        """Keep an unresolved extent (-1) distinct from its first missing column, if any."""
        x, y, z = source
        first = 1
        surface = self.still_water((x + dx, y - 1, z + dz))
        if surface is False:
            first = 2
            surface = self.still_water((x + 2 * dx, y - 1, z + 2 * dz))
        if surface is not True:
            return None, None
        for n in range(first + 1, limit + 1):
            surface = self.still_water((x + n * dx, y - 1, z + n * dz))
            if surface is not True:
                return (n, None) if surface is False else (-1, n)
        return -1, None

    def bent_water_crossing(self, source, landing, *, in_bounds=None, allow_ice=False):
        x, y, z = source
        a, b = landing[0] - x, landing[2] - z
        ax, az = (a // abs(a), 0), (0, b // abs(b))
        unknown = False
        if (allow_ice and abs(a) + abs(b) <= 16 and self.world._protocol == 2259 and self.ice_stance(source)
                and self.ice_stance(landing) and min(abs(a), abs(b)) >= _ICE_TURN_LEG):
            for first, second, dist in ((ax, az, abs(a)), (az, ax, abs(b))):
                corner = x + first[0] * dist, y, z + first[1] * dist
                bend = _WaterBend(corner, first, second, dist)
                span = abs(a) + abs(b)
                if in_bounds and not (bend.fits(in_bounds, span) and in_bounds(bend.at(span + 2, y))):
                    continue
                clear = self.turn_clearance(corner, ice_bend=bend)
                if clear is False:
                    continue
                lane = self.ice_lane(source, *first, span, bend=bend)
                if clear is True and isinstance(lane, _SurfaceSwim):
                    return lane
                unknown |= lane is None or (clear is None and lane is not False)
        if min(abs(a), abs(b)) < _TURN_LEG:
            return None if unknown else False
        for first, second, dist in ((ax, az, abs(a)), (az, ax, abs(b))):
            corner = x + first[0] * dist, y, z + first[1] * dist
            bend = _WaterBend(corner, first, second, dist)
            if in_bounds is not None and not bend.fits(in_bounds, abs(a) + abs(b)):
                continue
            shore = self.wading_water_crossing(source, *first, abs(a) + abs(b), bend=bend)
            if isinstance(shore, _WadingShore):
                return shore
            unknown |= shore is None
        if self.world._protocol == 2259 and self.world.hashed_runtime_ids and self.world._can_read_block_state():
            # An ordinary launch can use the surface approach through shallow
            # water. The destination determines the braking proof and controller.
            ice = 2 if allow_ice and self._ice_column(landing) is not False else 0
            for first, second, dist in ((ax, az, abs(a)), (az, ax, abs(b))):
                corner = x + first[0] * dist, y, z + first[1] * dist
                bend = _WaterBend(corner, first, second, dist)
                span = abs(a) + abs(b)
                if in_bounds is not None and (not bend.fits(in_bounds, span)
                                              or ice and not in_bounds(bend.at(span + ice, y))):
                    continue
                clear = self.surface_turn(bend, span, ice)
                if clear is True:
                    # Both ordinary and ice starts can turn after eight
                    # blocks and finish eight blocks later on the same ice.
                    return _SurfaceSwim(bend, span, ice, dry_to_ice=bool(ice))
                unknown |= clear is None
        return None if unknown else False

    def _ice_column(self, cell):
        x, y, z = cell
        floor = x, y - 1, z
        state = self.world._observed_vanilla(self.world.observed_block(floor))
        if state is not None and not state.ice_surface:
            return False
        return _terrain_verdict((None if state is None else True, self.world.air(floor, layer=1), self.flat_stance(cell),
                                 *(self.stance_clearance((x, h, z)) for h in range(y, y + 3))))

    def surface_lane(self, source, dx, dz, span, *, in_bounds=None):
        """A deep, shelf-free crossing between ordinary banks or two ice banks."""
        if self.world._protocol != 2259:
            return False
        if self.ice_stance(source):
            return self.ice_lane(source, dx, dz, span, in_bounds=in_bounds)
        # Keep room to start the liquid rise, as for a turn. Stay within
        # the twelve-block surface approach and its measured entry reserve.
        if not _TURN_LEG <= span <= 12:
            return False
        x, y, z = source
        runout = 2
        if in_bounds and not in_bounds((x + (span + runout) * dx, y, z + (span + runout) * dz)):
            return False
        # The surface scan can include one dry step before the first wet column.
        if self.still_water((x + 2 * dx, y - 1, z + 2 * dz)) is False:
            return False
        entry = 2 if self.still_water((x + dx, y - 1, z + dz)) is False else 1
        unknown = False
        for n in range(span + runout + 1):
            i, k = x + dx * n, z + dz * n
            checks = []
            if entry <= n < span:
                checks.extend(self.still_water((i, h, k)) for h in range(y - 3, y))
            else:
                # A full bank face at both lips, then ordinary support
                # through the dry braking distance.
                base = y - 3 if n in (entry - 1, span) else y - 1
                checks.extend(self.world._dry_full_support((i, h, k), excluded=_UNSTABLE_WATER_FOOTING,
                                                           ordinary_friction=True) for h in range(base, y))
            checks.extend(self.stance_clearance((i, h, k)) for h in range(y, y + 3))
            if False in checks:
                return False
            unknown |= None in checks
        return None if unknown else _SurfaceSwim(None, span, dry_runout=runout)

    def ice_lane(self, source, dx, dz, span, *, bend=None, in_bounds=None):
        """A surface swim to a flat ice bank with room to coast after release."""
        if self.world._protocol != 2259 or not self.ice_stance(source):
            return False
        x, y, z = source
        checks = []
        runout = 2 if bend or span < 8 else 3
        beyond = x + (span + 1) * dx, y - 1, z + (span + 1) * dz
        water = self.still_water(beyond) if bend is None else False
        if water is None:
            return None
        isolated = water
        if isolated:
            runout = 2
        if in_bounds and not in_bounds((x + (span + runout) * dx, y, z + (span + runout) * dz)):
            return False
        for i in range(span + 1 + runout):
            u, _, v = bend.at(i, y) if bend else (x + i * dx, y, z + i * dz)
            if 0 < i < span or isolated and i > span:
                checks.extend(self.still_water((u, level, v)) for level in range(y - 3, y))
                checks.extend(self.stance_clearance((u, level, v)) for level in range(y, y + 3))
            else:
                checks.append(self._ice_column((u, y, v)))
        verdict = _terrain_verdict(checks)
        return _SurfaceSwim(bend, span, runout, isolated) if verdict is True else verdict

    def surface_turn(self, bend, span, ice_runout):
        """A clear waterline around a deep elbow with an unobstructed dry runout."""
        y = bend.corner[1]

        def ordinary(floor):
            return self.world._dry_full_support(floor, excluded=_UNSTABLE_WATER_FOOTING, ordinary_friction=True)

        checks = [ordinary(bend.at(0, y - 1))]
        if ice_runout:
            checks.extend(self._ice_column(bend.at(n, y)) for n in range(span, span + ice_runout + 1))
        else:
            checks.extend(ordinary(bend.at(n, y - 1)) for n in (span, span + 1))
        if False in checks:
            return False
        for n in range(span if ice_runout else span + 2):
            if 0 < n < span:
                surface = self.still_water(bend.at(n, y - 1))
                if surface is False:
                    return False
                below = bend.at(n, y - 2)
                water = self.still_water(below)
                if water is False and n < bend.offset - 2:
                    water = ordinary(below)
                checks.extend((surface, water))
            checks.extend(self.stance_clearance(bend.at(n, h)) for h in range(y, y + 3))
        checks.append(self.turn_clearance(bend.corner))
        return _terrain_verdict(checks)

    def turn_clearance(self, corner, *, ice_bend=None):
        x, y, z = corner
        offsets = range(-_TURN_RADIUS, _TURN_RADIUS + 1)
        unknown = False
        # The ice controller clips the outside diagonal. Its swept body
        # cannot enter the column two ahead and two opposite the exit.
        outside = None
        if ice_bend is not None:
            outside = tuple(2 * (a - b) for a, b in zip(ice_bend.incoming, ice_bend.outgoing))
        for i in offsets:
            for j in offsets:
                if (i, j) == outside:
                    continue
                for h in range(-3, 3):
                    pos = x + i, y + h, z + j
                    ok = self.still_water(pos) if h < 0 else self.stance_clearance(pos)
                    if ok is False:
                        return False
                    unknown |= ok is None
        return None if unknown else True

    def wading_water_crossing(
        self, source, dx, dz, stride, *, stop_at_unknown_surface=False, bend=None, wet_start=False,
    ) -> _WadingShore | bool | None:
        if (not self.world.hashed_runtime_ids or self.world._protocol not in (2225, 2259)
                or self.world._protocol == 2259 and not self.world._can_read_block_state()):
            return False
        x, y, z = source

        def at(n, height):
            if bend is not None:
                return bend.at(n, height)
            return x + n * dx, height, z + n * dz

        def dry(n):
            return (self.world._dry_full_support(at(n, y - 1), excluded=_UNSTABLE_WATER_FOOTING),
                    self.stance_clearance(at(n, y), allow_vegetation=True), self.stance_clearance(at(n, y + 1)))

        # Heights in the lane are relative to the dry bank.
        if wet_start:
            y += 1
        entry = 0 if wet_start else 1
        first = self.still_water(at(entry, y - 1))
        if first is False:
            if wet_start:
                return False
            entry = 2
            first = self.still_water(at(2, y - 1))
            if first is False:
                return False
        checks = [ok for n in range(entry) for ok in dry(n)]
        depths = [0] * entry
        for n in range(entry, stride):
            surface = first if n == entry else self.still_water(at(n, y - 1))
            if surface is False:
                return False
            if surface is None and stop_at_unknown_surface:
                return None
            checks.append(surface)
            depth = 1
            for level in (y - 2, y - 3):
                water = self.still_water(at(n, level))
                if water is True:
                    depth += 1
                else:
                    checks.append(self.world._dry_full_support(at(n, level), excluded=_UNSTABLE_WATER_FOOTING)
                                  if water is False else None)
                    break
            depths.append(depth)
            checks.extend(self.stance_clearance(at(n, level)) for level in range(y, y + 3))
        checks.extend(dry(stride))
        runout = dry(stride + 1)
        straight_swim = (self.world._protocol == 2259 and not wet_start and bend is None
                         and depths[-1] == 1 and 3 in depths)
        adjacent_exit = self.world._protocol == 2259 and wet_start and stride == 1
        length = 2
        if (straight_swim or adjacent_exit) and runout[1] is False:
            # One dry landing can stop the exit if the next column has
            # a full step. Keep that face and its floor in the lane proof.
            checks.extend((
                runout[0],
                self.world._dry_full_support(at(stride + 1, y), excluded=_UNSTABLE_WATER_FOOTING,
                                             ordinary_friction=True),
                self.stance_clearance(at(stride + 1, y + 1), allow_vegetation=True),
            ))
            length = 1
        else:
            checks.extend(runout)
        checks.extend(self.stance_clearance(at(n, y + 2)) for n in (stride, stride + 1))
        if (verdict := _terrain_verdict(checks)) is not True:
            return verdict
        if bend is None and all(d == 1 for d in depths[entry:]):
            return _WadingShore(tuple(depths), None, entry, length=length)
        if wet_start or depths[-1] != 1 or 3 not in depths:
            return False
        deep, last_deep = depths.index(3), len(depths) - 1 - depths[::-1].index(3)
        shoal = last_deep + 1
        if (any(d != 3 for d in depths[deep:shoal])
                or any(b < a for a, b in zip(depths[:deep], depths[1:deep]))
                or any(a - b not in (0, 1) for a, b in zip(depths[shoal:], depths[shoal + 1:]))):
            return False
        if depths[shoal] == 1:
            # A direct rise from deep water meets a two-block face. The
            # top alone cannot rule out swimming into a recess below it.
            if not straight_swim:
                return False
            lower = self.world._dry_full_support(at(shoal, y - 3), excluded=_UNSTABLE_WATER_FOOTING)
            if lower is not True:
                return lower
        if bend is not None:
            # Keep the swim entry and the shelf approach outside the
            # steering area with a further two columns to settle heading.
            if deep > bend.offset - 5 or shoal < bend.offset + 5:
                return False
            if (clear := self.turn_clearance(bend.corner)) is not True:
                return clear
        return _WadingShore(tuple(depths), deep, shoal, length=length, bend=bend)

    def roofed_water_crossing(self, source, dx, dz, stride) -> _RoofedWaterShore | bool | None:
        if self.world._protocol != 2225 or not self.world.hashed_runtime_ids or stride != 4:
            return False
        x, y, z = source
        depth, headroom = 4, 2

        def at(column, level):
            return x + column * dx, level, z + column * dz

        # The backed banks and roof enclose the centered sweep. Neighbouring
        # shapes outside its width need no inferred collision data.
        checks = [self.stance_clearance(at(n, level)) for n in range(stride + 1)
                  for level in range(y, y + headroom)]
        checks.extend(self.world._dry_full_support(at(n, y + headroom)) for n in range(stride + 1))
        checks.extend(self.still_water(at(n, level)) for n in range(1, stride)
                      for level in range(y - depth, y))
        checks.extend(self.world._dry_full_support(at(n, level), excluded=_UNSTABLE_WATER_FOOTING)
                      for n in (0, stride) for level in range(y - depth, y))
        checks.extend(self.world._dry_full_support(at(stride + 1, level))
                      for level in range(y, y + headroom))
        if False in checks:
            return False
        return _RoofedWaterShore(depth, headroom) if all(checks) else None

    def still_water_crossing(
        self, source: tuple[int, int, int], dx: int, dz: int, stride: int,
    ) -> _OpenWaterShore | bool | None:
        """Return the dry length, a solid step at its end, and a shallow entry."""
        if self.world._protocol != 2225 or not self.world.hashed_runtime_ids:
            return False
        x, y, z = source

        def at(column, level):
            return x + column * dx, level, z + column * dz

        first = self.still_water(at(2, y - 1))
        if first is False:
            return False
        entry_floor = at(2, y - 3)
        entry_water = self.still_water(entry_floor)
        shallow_entry = entry_water is False
        required = [first, self.world._dry_full_support(entry_floor) if shallow_entry else entry_water]
        # A centered lane contains the full player width. The entry may be
        # shallower before the player submerges, and only the swept depth matters.
        for column in range(2, stride):
            if column == 2:
                required.append(self.still_water(at(column, y - 2)))
            else:
                required.extend(self.still_water(at(column, level)) for level in range(y - 3, y))
            required.extend(self.stance_clearance(at(column, level)) for level in range(y, y + 3))
        def dry_column(column):
            checks = (self.world._dry_full_support(at(column, y - 1), excluded=_UNSTABLE_WATER_FOOTING),
                      *(self.stance_clearance(at(column, level)) for level in range(y, y + 3)))
            return _terrain_verdict(checks)

        required.extend(dry_column(column) for column in (0, 1, stride))
        for column in (1, stride):
            required.extend(self.world._dry_full_support(at(column, level)) for level in range(y - 3, y - 1))
        if (verdict := _terrain_verdict(required)) is not True:
            return verdict

        # An observed full step contains the landing on a short bank. An
        # open bank needs enough supported ground for the airborne coast.
        for length in range(1, 5):
            column = stride + length
            dry = dry_column(column)
            if dry is True:
                continue
            if length >= 3:
                return _OpenWaterShore(length, False, shallow_entry)
            step = (
                self.world._dry_full_support(at(column, y), excluded=_UNSTABLE_WATER_FOOTING),
                self.world._dry_full_support(at(column, y - 1)),
                self.stance_clearance(at(column, y + 1)),
                self.stance_clearance(at(column, y + 2)),
            )
            if all(step):
                return _OpenWaterShore(length, True, shallow_entry)
            return False if dry is False and False in step else None
        return _OpenWaterShore(5, False, shallow_entry)
