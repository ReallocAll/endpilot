"""Execute the first dry route on the original session's sole input lane."""

import asyncio
from fractions import Fraction
from itertools import islice
from math import hypot, isfinite, isqrt, prod
from types import MappingProxyType

from ._navigation_motion import (
    _GOAL_RADIUS, _OPENING_NEUTRALS, NoDryMotion, compile_dry_motion, compile_dry_resume, opening_reverse,
)
from ._navigation_plan import NoDryRoute, _dry_route_candidates, plan_dry_region, plan_dry_route
from ._navigation_sections import SectionQuery
from ._navigation_terrain import TerrainFit, fit, fit_standing, signed_section, standing_box
from .client_clock import TICK_PERIOD_NS
from .compression import _NavigationWireError
from .navigation import FootGoal, NearXZGoal, NavigationResult, NavigationSubmission, XZGoal


def _route_window(opening, goal):
    x, eye, z = opening.ready
    start = int(x // 1), round(eye - 1.62), int(z // 1)
    if not -62 <= start[1] <= 317 or (x, z) != (start[0] + .5, start[2] + .5):
        raise ValueError("original_stance_unavailable")
    if abs(eye - 1.62 - start[1]) > 2**-14:
        raise ValueError("original_stance_unavailable")
    return _near_window(start, goal) if type(goal) is NearXZGoal else _goal_window(start, goal)


def _near_window(start, goal: NearXZGoal):
    x,z=goal.position
    radius=Fraction(goal.radius)
    if (start[0]-x)**2+(start[2]-z)**2<=int(radius**2):
        raise ValueError("near_goal_unobserved_at_opening")
    # Each candidate center leaves room for the full modeled stop tolerance.
    interior=radius-Fraction(_GOAL_RADIUS)
    if interior<0:
        raise ValueError("near_goal_outside_model_tolerance")
    squared=int(interior**2)
    r=isqrt(squared)
    y=start[1]
    lo,hi=(min(start[0],x-r),y,min(start[2],z-r)),(max(start[0],x+r),y,max(start[2],z+r))
    queries=_section_queries(standing_box(lo,hi).owners,start,(x,y,z))
    candidates=frozenset((a,y,b) for a in range(x-r,x+r+1) for b in range(z-r,z+r+1)
                         if (a-x)**2+(b-z)**2<=squared)
    bounds=lo[0],lo[2],hi[0],hi[2]
    return start,candidates,bounds,queries


def _goal_window(start, goal):
    gx, gz = goal.position[::2] if type(goal) is FootGoal else goal.position
    if (gx,gz) == start[::2]:
        raise ValueError("outside_terrain_window")
    # Section shape and owner count bound the window; the planner and input
    # compiler independently bound actual route work and frame count.
    end = gx, start[1], gz
    roles = standing_box(start, end)
    bounds = min(start[0], gx), min(start[2], gz), max(start[0], gx), max(start[2], gz)
    goal_y=goal.position[1] if type(goal) is FootGoal else None
    dy=goal_y-start[1] if goal_y is not None else 0
    if abs(dy)==2 and not -63<=goal_y<=317:
        raise ValueError("unsupported_goal_height")
    raise_known=dy in (1,2)
    # Exact higher goals need no lower floor. For an XZ goal use additional
    # head rows only from sections already required by the current/drop lane.
    lower_floor=frozenset() if raise_known else frozenset(
        (a,b-1,c) for a,b,c in roles.owners if b == start[1]-1)
    owners=roles.owners|lower_floor
    if start[1]<317 and (goal_y is None or raise_known):
        keys={signed_section(pos) for pos in owners}
        owners|=frozenset((a,b+1,c) for a,b,c in roles.owners
                          if b==start[1]+2 and (raise_known or signed_section((a,b+1,c)) in keys))
    if abs(dy)==2:
        # The same-direction one-level action already defines the permitted
        # signed keys. Add one owner row, but do not acquire a new section.
        base_y,step=(start[1]+3,1) if dy>0 else (start[1]-2,-1)
        extra=frozenset((a,b+step,c) for a,b,c in owners if b==base_y)
        if not {signed_section(p) for p in extra}<={signed_section(p) for p in owners}:
            raise ValueError("unsupported_goal_height_scope")
        owners|=extra
    return start, (gx, gz), bounds, _section_queries(owners,start,end)


def _section_queries(owners, start, end):
    if not 0<len(owners)<=4096:
        raise ValueError("invalid original terrain scope")
    try:
        return (SectionQuery(owners),)
    except ValueError:
        keys={signed_section(p) for p in owners}
        axes=tuple(zip(*keys,strict=True))
        spans=tuple(max(a)-min(a) for a in axes)
        # Split a dense three- or four-slice horizontal strip into two reads.
        span=max(spans)
        if (span not in (2,3) or spans[1]>1 or sum(d>1 for d in spans)!=1
                or len(keys)!=prod(d+1 for d in spans)):
            raise
        axis=spans.index(span)
        far=(max if end[axis]>start[axis] else min)(axes[axis])
        head,tail=set(),set()
        for pos in owners:
            (tail if abs(signed_section(pos)[axis]-far)<span-1 else head).add(pos)
        return SectionQuery(frozenset(head)),SectionQuery(frozenset(tail))


def _same_axis_detour(start, target, query, bounds):
    """Add a passing lane only where the original signed reply already covers it."""
    x,z = target
    if x != start[0] and z != start[2]:
        return query, bounds
    # One lateral cell permits passing a one-cell obstruction. Its outer
    # halo still needs proof, even if the lane was in the existing halo.
    axis = 0 if x == start[0] else 2
    i = axis//2
    keys = frozenset(query.keys)
    owners = query.owners
    extended = list(bounds)
    for edge,step in ((i,-1),(i+2,1)):
        lane = frozenset(
            (*p[:axis],p[axis]+step,*p[axis+1:]) for p in query.owners
            if p[axis] == bounds[edge]+step)
        if lane and all(signed_section(p) in keys for p in lane):
            owners |= lane
            extended[edge] += step
    if owners == query.owners or len(owners)>4096:
        return query, bounds
    return SectionQuery(owners), tuple(extended)


def _near_height_scope(start, goal, query):
    """Project adjacent heights only inside the same original reply."""
    point = XZGoal(goal.position)
    try:
        _, _, bounds, queries = _goal_window(start, point)
        if len(queries) != 1 or queries[0].keys != query.keys:
            return None
        required = queries[0].owners
        enlarged = SectionQuery(query.owners | required)
    except ValueError:
        return None
    y = start[1]
    extra = {y-1:y-2} if y > -63 else {}
    if y < 317:
        extra[y+2] = y+3
    region = query.owners | frozenset((x,extra[row],z) for x,row,z in query.owners if row in extra)
    combined = enlarged.owners | region
    keys = set(query.keys)
    if len(combined) <= 4096 and all(signed_section(cell) in keys for cell in combined):
        enlarged = SectionQuery(combined)
    else:
        region = None
    return point, bounds, required, region, enlarged


def _level_point_target(rows, start, goal):
    if type(goal) is FootGoal and goal.position[1] == start[1]:
        target = goal.position
    elif type(goal) is XZGoal:
        x,z = goal.position
        target = x,start[1],z
    else:
        return None
    cells = start,target
    fits = tuple(fit_standing(cell,cell,rows,feet_y=start[1]) for cell in cells)
    # An XZ call can choose another height. Use the planar path only when
    # the ordinary search cannot enter the original stance at all.
    if type(goal) is XZGoal and fits[0] is not TerrainFit.UNKNOWN:
        return None
    # Use the already-proven planar search only when a stance needs its
    # same-height support. Ordinary proved routes keep their existing search.
    if TerrainFit.UNKNOWN in fits and all(
            state is TerrainFit.CLEAR
            or state is TerrainFit.UNKNOWN and fit_standing(
                cell,cell,rows,feet_y=start[1],admit_top_slab=True) is TerrainFit.CLEAR
            for cell,state in zip(cells,fits,strict=True)):
        return target
    return None


def _compile_owned_point(rows, start, target, bounds, opening, goal, reverse, ticks, *,
                         sand_floors=None, detour=None, projected=None):
    goal_y=goal.position[1] if type(goal) is FootGoal else None
    routes=_dry_route_candidates(rows,start,target,bounds,excluded_heading=reverse,goal_y=goal_y,
                                 sand_floors=sand_floors,detour=detour,allow_flat_reverse=True,projected=projected)
    refusal=None
    for route in islice(routes,2):
        if type(goal) is FootGoal and route.cells[-1]!=goal.position:
            raise NoDryRoute("exact_goal_unproved")
        try:
            return route,compile_dry_motion(route,opening.ready,opening.look,max_frames=ticks,
                                            allow_flat_reverse=True)
        except NoDryMotion as error:
            if refusal is None:
                refusal=str(error)
    # No complete route raises NoDryRoute in the iterator, as does a spent
    # frontier budget. If complete candidates merely fail to compile, report
    # the original highest-ranked refusal; nothing has been sent.
    raise NoDryMotion(refusal)


class OwnedNavigation:
    def __init__(self, session, player_state, game_mode):
        self.session = session
        self.player_state = player_state
        self.game_mode = game_mode
        self.controls = session._navigation_controls
        self.packets = session.packets
        self.terrain = session._navigation_live_terrain
        self.wire = self.packets._claim_navigation_wire()
        opening = session._navigation_opening
        if opening is not None:
            self.terrain._bind(opening)
        self.packets.subscribe_raw(self._observe_play)
        self.packets.subscribe_reader_end(lambda _: self.terrain.close())
        self._retained = None

    def _observe_play(self, raw):
        self.terrain.observe_play(raw)
        if self.packets._original_play_order(raw) is not None:
            self.controls.observe(raw, self.session.player_id, self.session.player_unique_id)

    def _controls_current(self):
        state = self.player_state
        return (self.session._end_state.result is None and self.session._dimensions.active is None
                and state._ordinary_ground_controls() and not state.status_effects()
                and self.game_mode() == self.packets.protocol.binding.GameType.SURVIVAL
                and self.controls.current())

    def _wire_reason(self, error: _NavigationWireError, cut) -> str:
        if error.code == "wire_scope_unavailable":
            if cut is not None and cut.reason is not None:
                return cut.reason
            if self.session._end_state.result is not None or self.session._dimensions.active is not None:
                return "navigation_life_changed"
            if cut is not None and cut.current() and self.wire.terrain_current is not None:
                return "movement_state_unavailable"
        return error.code

    @staticmethod
    def _validate_budget(ticks, timeout):
        if type(ticks) is not int or not 4 < ticks <= 160:
            raise ValueError("owned navigation needs 5..160 input frames")
        if type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0:
            raise ValueError("owned navigation needs a finite positive timeout")

    def _result(self, status, frames, *, reason, start_tick, final_tick, opening_limit=0):
        entered = self.wire.next_tick - start_tick
        definite = max(0, self.wire.definite_auth_tick - start_tick + 1)
        if final_tick is not None and self.wire.definite_auth_tick == final_tick:
            disposition = "complete"
        elif entered > definite:
            disposition = "uncertain"
        elif entered:
            disposition = "aborted"
        else:
            disposition = "not_started"
        return NavigationResult(status, frames, reason=reason,
                                submission=NavigationSubmission(min(definite, opening_limit), disposition))

    async def navigate(self, goal, *, ticks, timeout):
        if self._retained is not None:
            retained, self._retained = self._retained, None
            return await self._resume(goal, retained, ticks=ticks, timeout=timeout)
        start_tick, final_tick = self.wire.next_tick, None

        def result(status, frames, *, reason):
            return self._result(status, frames, reason=reason, start_tick=start_tick,
                                final_tick=final_tick, opening_limit=_OPENING_NEUTRALS)

        if type(goal) not in (XZGoal, FootGoal, NearXZGoal):
            return result("rejected", 0, reason="unsupported_goal")
        self._validate_budget(ticks, timeout)
        opening = self.session._navigation_opening
        if opening is None:
            return result("unknown", 0, reason="original_stance_unavailable")
        if self.wire.task is not None or self.wire.retired:
            return result("unknown", 0, reason="opening_already_used")
        try:
            start, target, bounds, queries = _route_window(opening, goal)
            reverse = opening_reverse(opening.look)
        except ValueError as error:
            return result("unknown", 0, reason=str(error))
        goal_y=goal.position[1] if type(goal) is FootGoal else None
        if goal_y is not None and abs(goal_y-start[1])>2:
            return result("unknown", 0, reason="unsupported_goal_height")
        detour_owners = frozenset()
        near_height = None
        if goal_y == start[1] and len(queries)==1:
            widened,detour_bounds = _same_axis_detour(start,target,queries[0],bounds)
            detour_owners = widened.owners-queries[0].owners
            queries = (widened,)
        elif type(goal) is NearXZGoal and len(queries)==1:
            near_height = _near_height_scope(start, goal, queries[0])
            if near_height is not None:
                widened = near_height[-1]
                detour_owners = widened.owners-queries[0].owners
                queries = (widened,)
        submitted = 0
        authority_revision = self.player_state.flight_authorization_revision
        cut = None

        def terrain_current():
            return cut is not None and cut.current()

        def current():
            return (terrain_current() and self._controls_current()
                    and self.player_state.flight_authorization_revision == authority_revision)

        try:
            p = self.packets.protocol
            requests = tuple(query.packet(p) for query in queries)
            self.wire.begin(tuple(map(p.encode, requests)), terrain_current)
            async with asyncio.timeout(timeout) as action_timeout:
                await self.terrain.wait_announced(queries, opening)
                # Preserve existing Foot, region, split-read and resume semantics.
                sand_start = start if type(goal) is XZGoal and len(queries)==1 else None
                project_detour = sand_start is not None
                cut = self.terrain.begin(queries, opening, self.wire, sand_start=sand_start,
                                         detour_owners=detour_owners, project_detour=project_detour)
                rows = {}
                for request in requests:
                    await self.packets.send(request, _navigation_wire=self.wire)
                    await cut.ready.wait()
                    if not cut.current() or cut.rows_and_proof is None:
                        return result("unknown", 0, reason=cut.reason or "terrain_cut_unavailable")
                    if not current():
                        return result("unknown", 0, reason="movement_state_unavailable")
                    rows.update(cut.take(current))
                level_target = None
                if type(goal) is NearXZGoal:
                    base = {pos: row for pos, row in rows.items() if pos not in detour_owners} if detour_owners else rows
                    if near_height is not None and all(
                            fit_standing(cell,cell,base,feet_y=start[1],admit_top_slab=True) is TerrainFit.BLOCKED for cell in target):
                        point, point_bounds, needed, region, _ = near_height
                        watched = cut.detour_rows(rows)
                        if not needed <= watched.keys():
                            raise NoDryRoute("geometry_unproven")
                        point_rows = {cell: watched[cell] for cell in needed}
                        x,z = point.position
                        if region is not None and all(
                                fit(standing_box((x,y,z),(x,y,z)),point_rows) is TerrainFit.BLOCKED
                                for y in range(max(-63,start[1]-1),min(317,start[1]+1)+1)):
                            needed = region
                            if not needed <= watched.keys():
                                raise NoDryRoute("geometry_unproven")
                            route = plan_dry_region(
                                {cell: watched[cell] for cell in needed}, start, target, bounds,
                                excluded_heading=reverse, adjacent_levels=True)
                            frames = compile_dry_motion(route,opening.ready,opening.look,max_frames=ticks)
                        else:
                            route,frames = _compile_owned_point(
                                point_rows, start, point.position, point_bounds, opening, point, reverse, ticks)
                        if abs(route.cells[-1][1]-start[1]) != 1:
                            raise NoDryRoute("ordinary_plan_unavailable")
                        cut.watch_detour(needed)
                    else:
                        route = plan_dry_region(base, start, target, bounds,
                                                excluded_heading=reverse, allow_flat_reverse=True)
                        frames = compile_dry_motion(route, opening.ready, opening.look,
                                                    max_frames=ticks, allow_flat_reverse=True)
                    x,_,z=frames[-1].position
                    if hypot(x-goal.position[0]-.5,z-goal.position[1]-.5)>goal.radius:
                        raise NoDryMotion("near_goal_model_outside_original_disk")
                else:
                    detour = None
                    if detour_owners:
                        detour = cut.detour_rows(rows),detour_bounds
                        rows = {pos:row for pos,row in rows.items() if pos not in detour_owners}
                    level_target = _level_point_target(rows,start,goal)
                    if level_target is not None:
                        route = plan_dry_region(rows,start,frozenset((level_target,)),bounds,excluded_heading=reverse)
                        frames = compile_dry_motion(route,opening.ready,opening.look,max_frames=ticks)
                    else:
                        projected=cut.projected_detour(rows) if project_detour else None
                        route,frames=_compile_owned_point(rows,start,target,bounds,opening,goal,reverse,ticks,
                                                           sand_floors=cut.sand_floors,detour=detour,
                                                           projected=projected)
                        if projected is not None and projected[0].extra:
                            cut.promote_projection(projected[0])
                            rows=dict(projected[0])
                    if detour is not None:
                        xmin,zmin,xmax,zmax = bounds
                        if any(not (xmin<=x<=xmax and zmin<=z<=zmax) for x,_,z in route.cells):
                            cut.watch_detour()
                            rows = detour[0]

                cut.release_projection()
                final_tick = start_tick + len(frames) - 1
                if asyncio.get_running_loop().time()>=action_timeout.when():
                    raise TimeoutError
                for tick, frame in enumerate(frames, 1):
                    if tick > 1:
                        await asyncio.sleep(TICK_PERIOD_NS / 1_000_000_000)
                    await self.packets.send(frame.packet(self.packets.protocol, tick), _navigation_wire=self.wire)
                    submitted += tick > _OPENING_NEUTRALS
                terminal = frames[-1]
                if (type(goal) is not NearXZGoal and level_target is None
                        and all(cell[1]==start[1] for cell in route.cells)
                        and self.wire.park(p.encode(terminal.packet(p, self.wire.next_tick-1)))):
                    self._retained = terminal, MappingProxyType(rows), cut, asyncio.get_running_loop().time()
                return result("unknown", submitted, reason="effect_unobserved")
        except TimeoutError:
            return result("unknown", submitted, reason="navigation_timeout")
        except (NoDryRoute, NoDryMotion) as error:
            return result("unknown", submitted, reason=str(error))
        except _NavigationWireError as error:
            return result("unknown", submitted, reason=self._wire_reason(error, cut))
        except ConnectionError:
            return result("unknown", submitted, reason="navigation_transport_unavailable")
        except (RuntimeError, ValueError):
            return result("unknown", submitted, reason=self.terrain._closed or "navigation_interrupted")
        finally:
            if cut is not None:
                cut.release_projection()
            if self._retained is None:
                self.wire.retire()

    async def _resume(self, goal, retained, *, ticks, timeout):
        terminal, rows, cut, completed_at = retained
        start_tick, final_tick = self.wire.next_tick, None

        def result(status, frames, *, reason):
            return self._result(status, frames, reason=reason, start_tick=start_tick, final_tick=final_tick)

        submitted = 0
        try:
            self.wire.resume()
            if type(goal) not in (XZGoal, FootGoal):
                return result("rejected", 0, reason="unsupported_goal")
            self._validate_budget(ticks, timeout)
            async with asyncio.timeout(timeout) as action_timeout:
                # The cell is just a geometry index. The compiler uses the precise
                # previous submission, not a new READY or the goal's exact center.
                x, eye, z = terminal.position
                start = int(x // 1), round(eye - 1.62), int(z // 1)
                if type(goal) is FootGoal and goal.position[1] != start[1]:
                    raise NoDryRoute("unsupported_resume_goal")
                try:
                    _, target, bounds, queries = _goal_window(start, goal)
                except ValueError as error:
                    raise NoDryRoute("unsupported_resume_scope") from error
                off_axis=target[0]!=start[0] and target[1]!=start[2]
                needed=frozenset(pos for query in queries for pos in query.owners)
                missing=needed-rows.keys()
                if off_axis and (type(goal) is not FootGoal or missing or not needed<=cut.owners):
                    raise NoDryRoute("unsupported_resume_scope")
                if missing:
                    try:
                        # A missing projection in a previously read section is
                        # not permission to reopen that section's response lane.
                        fresh=SectionQuery(frozenset(missing))
                        rows=rows|await cut.add_cold(fresh, self.session._navigation_opening)
                    except ValueError as error:
                        raise NoDryRoute(cut.reason or "unsupported_resume_scope") from error
                reverse=opening_reverse(terminal.look) if off_axis else None
                route = plan_dry_route(rows, start, target, bounds, goal_y=start[1], flat_only=True,
                                       excluded_heading=reverse)
                if len(route.spans) != (2 if off_axis else 1):
                    raise NoDryRoute("unsupported_resume_scope")
                frames = compile_dry_resume(route, terminal, max_frames=ticks)
                final_tick = start_tick + len(frames) - 1
                period = TICK_PERIOD_NS / 1_000_000_000
                loop = asyncio.get_running_loop()
                remaining = completed_at + period - loop.time()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                p = self.packets.protocol
                for tick, frame in enumerate(frames, self.wire.next_tick):
                    if submitted:
                        await asyncio.sleep(period)
                    # Compilation can consume the deadline without yielding.
                    if loop.time() >= action_timeout.when():
                        raise TimeoutError
                    await self.packets.send(frame.packet(p, tick), _navigation_wire=self.wire)
                    submitted += 1
                return result("unknown", submitted, reason="effect_unobserved")
        except TimeoutError:
            return result("unknown", submitted, reason="navigation_timeout")
        except (NoDryRoute, NoDryMotion) as error:
            return result("unknown", submitted, reason=str(error))
        except _NavigationWireError as error:
            return result("unknown", submitted, reason=self._wire_reason(error, cut))
        except ConnectionError:
            return result("unknown", submitted, reason="navigation_transport_unavailable")
        except RuntimeError:
            return result("unknown", submitted, reason="navigation_interrupted")
        finally:
            self.wire.retire()
