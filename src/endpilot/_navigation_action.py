"""Execute the first dry route on the original session's sole input lane."""

import asyncio
from fractions import Fraction
from itertools import islice
from math import hypot, isfinite, isqrt, prod
from types import MappingProxyType

from ._navigation_motion import (
    _GOAL_RADIUS, _MAX_PROGRAM_FRAMES, _OPENING_NEUTRALS, NoDryMotion, _forward_reentry_spans,
    compile_dry_motion, compile_dry_resume, forward_tail, opening_reverse,
)
from ._navigation_plan import (
    DryRoute, NoDryRoute, PointSupport, _dry_region_candidates, _dry_route_candidates,
    _Search, _nominate_continuous_descent, _rolling_goal_routes, _signed_frontier_routes, plan_dry_route, point_support,
)
from ._navigation_sections import SectionQuery
from ._navigation_terrain import (
    TerrainFit, TerrainRoles, fit, fit_standing, projected_standing_owners, signed_section, standing_box,
)
from ._navigation_window import (
    _rolling_followup, _rolling_frontier_exit, _rolling_goalward_faces, _rolling_lower_goal_scope,
    _rolling_route_owners, _rolling_side_faces, _rolling_windows, _select_rolling_face,
)
from .client_clock import TICK_PERIOD_NS
from .compression import _NavigationWireError
from .navigation import FootGoal, NearXZGoal, NavigationModeledArrival, NavigationResult, NavigationSubmission, XZGoal


def _opening_cell(opening):
    x, eye, z = opening.ready
    start = int(x // 1), round(eye - 1.62), int(z // 1)
    if not -62 <= start[1] <= 317 or (x, z) != (start[0] + .5, start[2] + .5):
        raise ValueError("original_stance_unavailable")
    if abs(eye - 1.62 - start[1]) > 2**-14:
        raise ValueError("original_stance_unavailable")
    return start


def _route_window(opening, goal):
    start = _opening_cell(opening)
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


def _near_center_head(start, goal, queries):
    """Reuse an already requested key set to try a known center, not a narrower goal."""
    try:
        point = XZGoal(goal.position)
        _, target, bounds, point_queries = _goal_window(start, point)
        head, tail = queries
        if len(point_queries) != 1 or point_queries[0].keys != head.keys:
            return None
        center = point_queries[0]
        extended = SectionQuery(head.owners | center.owners)
        if len(extended.owners) + len(tail.owners) <= 4096:
            return point, target, bounds, center, extended
    except ValueError:
        pass
    return None


def _near_goal_distance(frame, goal):
    x, _, z = frame.position
    return hypot(x - goal.position[0] - .5, z - goal.position[1] - .5)


def _compile_near_region(rows, start, target, bounds, opening, goal, reverse, ticks, *,
                         adjacent_levels=False, projected=None):
    routes = _dry_region_candidates(
        rows, start, target, bounds, excluded_heading=reverse,
        adjacent_levels=adjacent_levels, allow_flat_reverse=not adjacent_levels,
        projected=projected)
    return _compile_candidates(routes, opening, goal, ticks, not adjacent_levels)


def _compile_near_height(probe, watched, start, target, bounds, opening, goal, reverse, ticks):
    """Choose an adjacent-height route and return the owners it needs watched."""
    point, point_bounds, needed, region, _ = probe
    if not needed <= watched.keys():
        raise NoDryRoute("geometry_unproven")
    point_rows = {cell: watched[cell] for cell in needed}
    x, z = point.position
    if region is not None and all(
            fit(standing_box((x,y,z), (x,y,z)), point_rows) is TerrainFit.BLOCKED
            for y in range(max(-63, start[1]-1), min(317, start[1]+1)+1)):
        needed = region
        if not needed <= watched.keys():
            raise NoDryRoute("geometry_unproven")
        route, frames = _compile_near_region(
            {cell: watched[cell] for cell in needed}, start, target, bounds, opening, goal,
            reverse, ticks, adjacent_levels=True)
    else:
        route, frames = _compile_owned_point(
            point_rows, start, point.position, point_bounds, opening, point, reverse, ticks)
    if abs(route.cells[-1][1] - start[1]) != 1:
        raise NoDryRoute("ordinary_plan_unavailable")
    return route, frames, needed


def _try_near_center(probe, clean, start, opening, goal, reverse, ticks):
    """Try one bounded exact member from the first original signed reply."""
    point, target, bounds, center, _ = probe
    if not center.owners <= clean.keys():
        return None
    try:
        routes = _dry_route_candidates(
            {pos: clean[pos] for pos in center.owners}, start, target, bounds,
            excluded_heading=reverse, max_work=64, allow_flat_reverse=True)
        route, frames = _compile_candidates(routes, opening, point, ticks, True)
    except (NoDryRoute, NoDryMotion):
        return None
    if _near_goal_distance(frames[-1], goal) <= goal.radius:
        return route, frames
    return None


def _compile_owned_point(rows, start, target, bounds, opening, goal, reverse, ticks, *,
                         sand_floors=None, detour=None, projected=None,
                         support: PointSupport=PointSupport.ORDINARY, allow_shallow: bool=False,
                         original_point_query: SectionQuery | None=None):
    goal_y=goal.position[1] if type(goal) is FootGoal else None
    ordinary=support is PointSupport.ORDINARY
    lower=(target[0],start[1]-1,target[1])
    fitted_drop_end=(
        lower if goal_y in (None,lower[1]) and ordinary and type(goal) in (FootGoal,XZGoal)
        and sand_floors is None and original_point_query is not None
        and rows.keys()==original_point_query.owners else None
    )
    routes=_dry_route_candidates(rows,start,target,bounds,excluded_heading=reverse,goal_y=goal_y,
                                 sand_floors=sand_floors,detour=detour,allow_flat_reverse=ordinary,
                                 projected=projected,support=support,allow_shallow=allow_shallow,
                                 fitted_drop_end=fitted_drop_end)
    return _compile_candidates(routes,opening,goal,ticks,ordinary,limit=2 if ordinary else 1)


def _compile_candidates(routes, opening, goal, ticks, allow_flat_reverse, *, limit=2):
    refusal=None
    for route in islice(routes,limit):
        if type(goal) is FootGoal and route.cells[-1]!=goal.position:
            raise NoDryRoute("exact_goal_unproved")
        try:
            return route,compile_dry_motion(route,opening.ready,opening.look,max_frames=ticks,
                                            allow_flat_reverse=allow_flat_reverse and route.feet_plane is None)
        except NoDryMotion as error:
            if refusal is None:
                refusal=str(error)
    # No complete route raises NoDryRoute in the iterator, as does a spent
    # frontier budget. If complete candidates merely fail to compile, report
    # the original highest-ranked refusal; nothing has been sent.
    raise NoDryMotion(refusal)


def _promote_projection(cut, projected, route, start):
    """Promote signed dependencies and return the existing level sweep proof."""
    rows,_=projected
    selected=None
    if all(cell[1]==start[1] for cell in route.cells):
        selected=projected_standing_owners(route.cells,rows)
        if selected is None:
            raise NoDryRoute("projected_route_geometry_unproven")
    return cut.promote_projection(rows,selected=selected), selected


def _cold_frontier_route(rows, start, goal, cold: SectionQuery):
    """Select a flat progress stop before an exact unread signed section."""
    if type(goal) is not XZGoal:
        return None
    gx,gz = goal.position
    x,y,z = start
    dx,dz = gx-x,gz-z
    if bool(dx)==bool(dz):
        return None
    step = (dx>0)-(dx<0),0,(dz>0)-(dz<0)
    cold_keys = frozenset(cold.keys)
    if any(signed_section(pos) in cold_keys for pos in rows):
        return None
    path = [start]  # Every accepted step is strictly closer to the unchanged goal.
    for _ in range(abs(dx)+abs(dz)):
        previous = path[-1]
        following = tuple(a+b for a,b in zip(previous,step,strict=True))
        roles = standing_box(previous,following)
        missing = roles.owners-rows.keys()
        if not missing:
            if fit_standing(previous,following,rows,feet_y=y) is not TerrainFit.CLEAR:
                return None
            path.append(following)
            continue
        # Check observed geometry separately: missing rows can mask a known wall.
        if len(path)<2 or not missing<=cold.owners:
            return None
        present = roles.owners-missing
        known = TerrainRoles(present, roles.support&present, roles.body&present)
        if fit(known,rows) is not TerrainFit.CLEAR:
            return None
        return DryRoute(tuple(path))
    return None


def _cold_frontier_prefix(rows, start, goal, opening, cold: SectionQuery, ticks):
    route = _cold_frontier_route(rows,start,goal,cold)
    if route is None:
        return None
    try:
        frames = compile_dry_motion(route,opening.ready,opening.look,max_frames=ticks,
                                    allow_flat_reverse=True)
    except NoDryMotion:
        return None
    terminal = frames[-1]
    if terminal.effort or terminal.jump_edge or any(terminal.delta):
        return None
    return route,frames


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
        self._diagnostic_reference_door = False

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

    def _completion_reason(self, cut) -> str:
        # The last lower-link await can dispatch an invalidation while its
        # receipt remains complete. Neither outcome confirms a server effect.
        if cut.reason == "play_reader_ended":
            return "play_reader_unavailable"
        if cut.reason is not None:
            return cut.reason
        self.wire._require_owner()
        return "effect_unobserved"

    def _modeled_arrival(self, goal, terminal, final_tick, reason, deadline) -> NavigationModeledArrival | None:
        # Unlike a complete local write, this estimate also requires the
        # original motion authority to survive the last transport await.
        active = self.wire.terrain_current
        if (reason != "effect_unobserved" or final_tick is None or active is None
                or not active() or self.wire._unapplied()):
            return None
        if not all(map(isfinite, terminal.position)):
            return None
        x, eye, z = terminal.position
        # The model stops on a proved integer or 1/16 support plane; some
        # phases retain the READY eye offset and others use nominal 1.62.
        feet_y = round((eye - 1.62) * 16) / 16
        if abs(eye - feet_y - 1.62) > 2**-14:
            return None
        if type(goal) is NearXZGoal:
            if _near_goal_distance(terminal, goal) > goal.radius:
                return None
        else:
            if type(goal) is FootGoal and feet_y != goal.position[1]:
                return None
            tx, tz = goal.position[::2] if type(goal) is FootGoal else goal.position
            if hypot(x - tx - .5, z - tz - .5) > _GOAL_RADIUS:
                return None
        protocol = self.packets.protocol
        if (not self.wire._neutral_boundary(protocol.encode(terminal.packet(protocol, final_tick)))
                or asyncio.get_running_loop().time() >= deadline):
            return None
        return NavigationModeledArrival((x, feet_y, z), final_tick)

    @staticmethod
    def _validate_budget(ticks, timeout):
        if type(ticks) is not int or not 4 < ticks <= 160:
            raise ValueError("owned navigation needs 5..160 input frames")
        if type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0:
            raise ValueError("owned navigation needs a finite positive timeout")

    def _result(self, status, frames, *, reason, start_tick, final_tick, opening_limit=0, modeled_arrival=None):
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
        return NavigationResult(
            status, frames, reason=reason,
            submission=NavigationSubmission(min(definite, opening_limit), disposition),
            modeled_arrival=modeled_arrival if disposition == "complete" else None,
        )

    async def navigate(self, goal, *, ticks, timeout):
        reference_door = self._diagnostic_reference_door is True
        self._diagnostic_reference_door = False
        if self._retained is not None:
            retained, self._retained = self._retained, None
            return await self._resume(goal, retained, ticks=ticks, timeout=timeout)
        start_tick, final_tick = self.wire.next_tick, None

        def result(status, frames, *, reason, modeled_arrival=None):
            return self._result(status, frames, reason=reason, start_tick=start_tick,
                                final_tick=final_tick, opening_limit=_OPENING_NEUTRALS,
                                modeled_arrival=modeled_arrival)

        if type(goal) not in (XZGoal, FootGoal, NearXZGoal):
            return result("rejected", 0, reason="unsupported_goal")
        if (type(ticks) is int and _MAX_PROGRAM_FRAMES<ticks<2**64 and type(goal) is XZGoal
                and (opening:=self.session._navigation_opening) is not None):
            try:
                start = _opening_cell(opening)
            except ValueError as error:
                return result("unknown",0,reason=str(error))
            if start[::2]!=goal.position:
                self._validate_budget(_MAX_PROGRAM_FRAMES,timeout)
                return await self._navigate_rolling(goal,start,opening,ticks=ticks,timeout=timeout)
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
            raw_requests = tuple(map(p.encode, requests))
            center_probe = None
            defer_tail = False
            initial_queries = queries
            if type(goal) is NearXZGoal and len(queries)==2:
                center_probe = _near_center_head(start, goal, queries)
                if center_probe is not None:
                    widened = center_probe[-1]
                    if p.encode(widened.packet(p)) != raw_requests[0]:
                        center_probe = None
                    else:
                        defer_tail = not self.terrain._can_request(queries[1])
                        initial_queries = (widened,) if defer_tail else (widened, queries[1])
                        detour_owners = widened.owners - queries[0].owners
            try_frontier = (type(goal) is XZGoal and len(queries)==2
                            and (start[0]==target[0])!=(start[2]==target[1])
                            and all(self.terrain._can_request(q) for q in queries))
            self.wire.begin(raw_requests, terrain_current, optional_opening_tail=defer_tail or try_frontier)
            async with asyncio.timeout(timeout) as action_timeout:
                await self.terrain.wait_announced(initial_queries, opening)
                # Preserve existing Foot, region, split-read and resume semantics.
                sand_start = start if type(goal) is XZGoal and len(queries)==1 else None
                project_detour = len(queries)==1 and type(goal) in (XZGoal,NearXZGoal)
                if try_frontier:
                    initial_queries = queries[:1]
                cut = self.terrain.begin(initial_queries, opening, self.wire, sand_start=sand_start,
                                         detour_owners=detour_owners, project_detour=project_detour,
                                         collect_clearance=(type(goal) is XZGoal and len(queries)==1))
                rows = {}
                for request in requests[:len(initial_queries)]:
                    if defer_tail and asyncio.get_running_loop().time() >= action_timeout.when():
                        raise TimeoutError
                    await self.packets.send(request, _navigation_wire=self.wire)
                    await cut.ready.wait()
                    if not cut.current() or cut.rows_and_proof is None:
                        return result("unknown", 0, reason=cut.reason or "terrain_cut_unavailable")
                    if not current():
                        return result("unknown", 0, reason="movement_state_unavailable")
                    rows.update(cut.take(current))
                center_plan = None
                if defer_tail:
                    center_plan = _try_near_center(
                        center_probe, cut.detour_rows(rows), start, opening, goal, reverse, ticks)
                    if center_plan is None:
                        rows = {pos: rows[pos] for pos in queries[0].owners if pos in rows}
                        try:
                            rows.update(await cut.add_cold(queries[1], opening, opening_tail=True,
                                                           deadline=action_timeout.when()))
                        except ValueError:
                            if cut.reason is None:
                                raise
                            return result("unknown", 0, reason=cut.reason)
                        detour_owners = frozenset()
                    else:
                        self.wire.resolve_opening_tail(raw_requests[1], use=False)
                        cut.watch_detour(center_probe[3].owners)
                frontier = None
                if try_frontier:
                    frontier = _cold_frontier_prefix(rows,start,goal,opening,queries[1],ticks)
                    if frontier is not None and len(frontier[1]) < ticks:
                        self.wire.resolve_opening_tail(raw_requests[1], use=False)
                    else:
                        frontier = None
                        rows.update(await cut.add_cold(queries[1], opening, opening_tail=True,
                                                       deadline=action_timeout.when()))
                support = PointSupport.ORDINARY
                can_park = False
                selected = None
                if frontier is not None:
                    route, frames = frontier
                elif center_plan is not None:
                    route, frames = center_plan
                elif type(goal) is NearXZGoal:
                    base = {pos: row for pos, row in rows.items() if pos not in detour_owners} if detour_owners else rows
                    if near_height is not None and all(
                            fit_standing(cell,cell,base,feet_y=start[1],admit_top_slab=True) is TerrainFit.BLOCKED for cell in target):
                        route, frames, needed = _compile_near_height(
                            near_height, cut.detour_rows(rows), start, target, bounds,
                            opening, goal, reverse, ticks)
                        cut.watch_detour(needed)
                    else:
                        projected=cut.projected_detour(base)
                        try:
                            route, frames = _compile_near_region(
                                base, start, target, bounds, opening, goal, reverse, ticks,
                                projected=projected)
                        except NoDryRoute as error:
                            # A nominal plane can have clear target cells but no
                            # route to them; try the same signed center proof once.
                            if center_probe is None or defer_tail or str(error)!="geometry_unproven":
                                raise
                            if not current():
                                return result("unknown", 0, reason=cut.reason or "movement_state_unavailable")
                            if asyncio.get_running_loop().time() >= action_timeout.when():
                                raise TimeoutError
                            center_plan = _try_near_center(
                                center_probe, cut.detour_rows(rows), start, opening, goal, reverse, ticks)
                            if center_plan is None:
                                raise
                            route, frames = center_plan
                            cut.watch_detour(center_probe[3].owners)
                        if projected is not None and projected[0].extra:
                            base,selected=_promote_projection(cut,projected,route,start)
                        # This same-plane Near action never parks. Reprove
                        # the whole selected sweep without slab or sand grants.
                        if len(queries)==1:
                            if selected is None:
                                selected=projected_standing_owners(route.cells,base)
                            if selected is not None:
                                cut.watch_motion(selected)
                    if _near_goal_distance(frames[-1], goal) > goal.radius:
                        raise NoDryMotion("near_goal_model_outside_original_disk")
                else:
                    detour = None
                    if detour_owners:
                        detour = cut.detour_rows(rows),detour_bounds
                        rows = {pos:row for pos,row in rows.items() if pos not in detour_owners}
                    support=point_support(rows,start,target,goal.position[1] if type(goal) is FootGoal else None)
                    projected=(cut.projected_detour(rows)
                               if project_detour and support is PointSupport.ORDINARY else None)
                    try:
                        route,frames=_compile_owned_point(rows,start,target,bounds,opening,goal,reverse,ticks,
                                                           sand_floors=cut.sand_floors,detour=detour,
                                                           projected=projected,support=support,
                                                           original_point_query=(
                                                               queries[0] if len(queries)==1 and (
                                                                   type(goal) is FootGoal or not cut.clearance_actor_rows)
                                                               else None),
                                                           allow_shallow=(project_detour and
                                                               getattr(self.session,"reported_server_version",None)=="1.26.65"))
                    except NoDryRoute as error:
                        actors = cut.clearance_actor_rows
                        if (actors is None or str(error)!="geometry_unproven" or not cut.current()
                                or cut.sand_floors is not None or not rows.keys() | actors.keys() <= cut.owners):
                            raise
                        from ._navigation_clearance import compile_signed_clearance
                        context = cut.projected_detour(rows | {pos: row for pos, (_,row) in actors.items()})
                        if context is None:
                            raise
                        proof = compile_signed_clearance(rows, actors, context[0], start, target,
                                                         bounds, opening, reverse, ticks,
                                                         reference_door=reference_door)
                        if proof is None:
                            raise
                        frames, needed = proof
                        if not cut.watch_clearance(context[0],needed):
                            return result("unknown",0,reason=cut.reason)
                        # Keep the entire original cut and used same-reply
                        # dependencies. No park, contact, or arrival grant.
                    else:
                        cut.clearance_actor_rows = None
                        if projected is not None and projected[0].extra and route.feet_plane is None:
                            rows,selected=_promote_projection(cut,projected,route,start)
                        if detour is not None:
                            xmin,zmin,xmax,zmax = bounds
                            if any(not (xmin<=x<=xmax and zmin<=z<=zmax) for x,_,z in route.cells):
                                cut.watch_detour()
                                rows = detour[0]
                        can_park = (support is PointSupport.ORDINARY and route.feet_plane is None
                                    and all(cell[1] == start[1] for cell in route.cells))
                        if can_park and len(queries) == 1 and cut.sand_floors is None and rows.keys() == cut.owners:
                            if selected is None:
                                selected = projected_standing_owners(route.cells,rows)
                            if selected is not None:
                                cut.watch_motion(selected, may_park=True)

                cut.release_projection()
                head_tick = start_tick + len(frames) - 1
                if frontier is None:
                    final_tick = head_tick
                if asyncio.get_running_loop().time()>=action_timeout.when():
                    raise TimeoutError
                for tick, frame in enumerate(frames, 1):
                    if tick > 1:
                        await asyncio.sleep(TICK_PERIOD_NS / 1_000_000_000)
                    await self.packets.send(frame.packet(self.packets.protocol, tick), _navigation_wire=self.wire)
                    submitted += tick > _OPENING_NEUTRALS
                terminal = frames[-1]
                reason = self._completion_reason(cut)
                if frontier is not None and reason == "effect_unobserved":
                    tail = queries[1]
                    if not self.terrain._can_request(tail):
                        return result("unknown", submitted, reason="frontier_terrain_unavailable")
                    if not self.wire.park(p.encode(terminal.packet(p, head_tick)), frontier=raw_requests[1]):
                        return result("unknown", submitted, reason="frontier_handoff_unavailable")
                    self.wire.resume()
                    # The exact original announced tail is still current; no publisher wait.
                    next_input_at = asyncio.get_running_loop().time() + TICK_PERIOD_NS / 1_000_000_000
                    try:
                        rows.update(await cut.add_cold(tail, opening, deadline=action_timeout.when()))
                    except ValueError:
                        return result("unknown", submitted, reason=cut.reason or "frontier_terrain_unavailable")
                    stop = route.cells[-1]
                    try:
                        successor = plan_dry_route(rows,stop,target,bounds,goal_y=stop[1],flat_only=True)
                        if len(successor.spans) != 1:
                            raise NoDryRoute("successor_unavailable")
                        remaining = ticks-len(frames)
                        frames = compile_dry_resume(successor,terminal,max_frames=remaining)
                    except (NoDryRoute, NoDryMotion) as error:
                        return result("unknown", submitted, reason=f"frontier_{error}")
                    final_tick = self.wire.next_tick + len(frames) - 1
                    for tick, frame in enumerate(frames, self.wire.next_tick):
                        delay = next_input_at - asyncio.get_running_loop().time()
                        if delay > 0:
                            await asyncio.sleep(delay)
                        if asyncio.get_running_loop().time() >= action_timeout.when():
                            raise TimeoutError
                        await self.packets.send(frame.packet(p, tick), _navigation_wire=self.wire)
                        submitted += 1
                        next_input_at = asyncio.get_running_loop().time() + TICK_PERIOD_NS / 1_000_000_000
                    reason = self._completion_reason(cut)
                modeled = None if reference_door else self._modeled_arrival(
                    goal, frames[-1], final_tick, reason, action_timeout.when())
                if (reason == "effect_unobserved" and can_park and cut.restore_park_watch()
                        and self.wire.park(p.encode(terminal.packet(p, self.wire.next_tick-1)))):
                    self._retained = terminal, MappingProxyType(rows), cut, asyncio.get_running_loop().time()
                return result("unknown", submitted, reason=reason, modeled_arrival=modeled)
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

    async def _navigate_rolling(self, goal, start, opening, *, ticks, timeout):
        start_tick,final_tick,submitted = self.wire.next_tick,None,0

        def result(reason, modeled_arrival=None):
            return self._result("unknown",submitted,reason=reason,start_tick=start_tick,
                                final_tick=final_tick,opening_limit=_OPENING_NEUTRALS,
                                modeled_arrival=modeled_arrival)

        if self.wire.task is not None or self.wire.retired:
            return result("opening_already_used")
        windows = _rolling_windows(start,goal)
        goal_cell = goal.position[0],start[1],goal.position[1]
        dynamic = start[0]!=goal_cell[0] and start[2]!=goal_cell[2]
        axis = max((0,2),key=lambda i:abs(goal_cell[i]-start[i]))
        step = 1 if goal_cell[axis]>start[axis] else -1
        try:
            end,query = next(windows)
        except ValueError as error:
            return result(str(error))
        if end==goal_cell:
            # Preserve ordinary clearance and point rules for a single cut.
            return await self.navigate(goal,ticks=_MAX_PROGRAM_FRAMES,timeout=timeout)
        cut,terminal = None,None
        lower_scope_used = False
        predecessor = None
        forward_history = () if getattr(self.session,"reported_server_version",None)=="1.26.65" else None
        authority_revision = self.player_state.flight_authorization_revision

        def terrain_current():
            return cut is not None and cut.current()

        def current():
            return (terrain_current() and self._controls_current()
                    and self.player_state.flight_authorization_revision==authority_revision)

        p,loop = self.packets.protocol,asyncio.get_running_loop()
        try:
            request = query.packet(p)
            self.wire.begin((p.encode(request),),terrain_current,rolling_frontier=True)
            async with asyncio.timeout(timeout) as deadline:
                await self.terrain.wait_announced((query,),opening)
                cut = self.terrain.begin((query,),opening,self.wire,project_detour=True,rolling_projection=True)
                await self.packets.send(request,_navigation_wire=self.wire)
                await cut.ready.wait()
                rows = dict(cut.take(current))
                next_at = loop.time()
                while True:
                    next_window = None
                    remaining = min(_MAX_PROGRAM_FRAMES,ticks-(self.wire.next_tick-start_tick))
                    projected = selected = None
                    progress_only = False
                    reverse = opening_reverse((opening if terminal is None else terminal).look)

                    def compile_leg(route):
                        if terminal is None:
                            return compile_dry_motion(route,opening.ready,opening.look,max_frames=remaining,
                                                      allow_flat_reverse=True,forward_history=forward_history)
                        return compile_dry_resume(route,terminal,max_frames=remaining,
                                                  forward_history=forward_history)

                    if dynamic:
                        faces = _rolling_goalward_faces(start,goal,cut.keys)
                        side = ()
                        if faces is not None:
                            if terminal is not None:
                                side = tuple(face for face in _rolling_side_faces(start,goal,cut.keys)
                                             if self.terrain._can_request(face[3]))
                            if not faces and not side:
                                return result("frontier_scope_unavailable")
                            faces = tuple(face for face in faces if self.terrain._can_request(face[3]))
                            if not faces and not side:
                                return result("frontier_terrain_unavailable")
                    else:
                        faces = None if end[axis]==goal_cell[axis] else ()
                    if faces is None:
                        goal_x,goal_z = goal.position
                        bounds = min(start[0],goal_x),min(start[2],goal_z),max(start[0],goal_x),max(start[2],goal_z)
                        try:
                            route = plan_dry_route(rows,start,goal.position,bounds,goal_y=start[1],flat_only=True)
                            frames = compile_leg(route)
                        except (NoDryRoute,NoDryMotion) as error:
                            projected,pbounds = cut.projected_frontier(rows)
                            failure = str(error)
                            search = _Search(projected,pbounds,2048) if predecessor is not None else None
                            for route in _rolling_goal_routes(projected,start,goal.position,pbounds,
                                                               excluded_heading=reverse,_search=search):
                                if loop.time()>=deadline.when():
                                    raise TimeoutError
                                try:
                                    frames = compile_leg(route)
                                except NoDryMotion as refusal:
                                    failure = str(refusal)
                                    continue
                                break
                            else:
                                # A known empty goal band can justify a single
                                # lower read, not a lower pose or movement.
                                if not lower_scope_used and terminal is not None:
                                    lower = _rolling_lower_goal_scope(projected,start,goal,cut.keys)
                                    if lower is not None:
                                        lower_query,air_owners = lower
                                        if not self.terrain._can_request(lower_query):
                                            return result("frontier_lower_terrain_unavailable")
                                        rows = cut.promote_projection(projected,selected=air_owners)
                                        neutral = p.encode(terminal.packet(p,self.wire.next_tick-1))
                                        lower_scope_used = True
                                        rows.update(await cut.add_cold(
                                            lower_query,opening,deadline=deadline.when(),
                                            rolling_terminal=neutral,lower_support=True,
                                        ))
                                        continue
                                if (search is None or forward_history is None or not current()
                                        or self.wire._unapplied()):
                                    return result(f"frontier_{failure}")
                                cursor,definite_tick,owners = predecessor
                                if (cursor is not terminal._contact_tail or definite_tick!=self.wire.next_tick-1
                                        or not owners<=cut.owners or not owners<=rows.keys()
                                        or not self.wire._neutral_boundary(p.encode(terminal.packet(p,definite_tick)))):
                                    return result(f"frontier_{failure}")
                                self.wire._require_owner()
                                try:
                                    nomination = _nominate_continuous_descent(
                                        search,start,goal.position,reverse=reverse,
                                        expired=lambda: loop.time()>=deadline.when())
                                    if nomination is None:
                                        return result(f"frontier_{failure}")
                                    from ._navigation_contact import compile_continuous_descent
                                    frames = compile_continuous_descent(
                                        nomination,projected,cursor,max_frames=remaining,forward_history=forward_history)
                                    if (not 0<len(frames)<=remaining or frames[-1].effort or frames[-1].jump_edge
                                            or any(frames[-1].delta) or _forward_reentry_spans(frames,forward_history)):
                                        return result(f"frontier_{failure}")
                                    if loop.time()>=deadline.when():
                                        raise TimeoutError
                                    if not current() or self.wire._unapplied():
                                        return result(f"frontier_{failure}")
                                except (NoDryRoute,NoDryMotion):
                                    return result(f"frontier_{failure}")
                                selected,progress_only = nomination.owners,True
                    elif dynamic:
                        projected,pbounds = cut.projected_frontier(rows)
                        route,frames,next_window,selected = _select_rolling_face(
                            projected,start,goal,pbounds,cut.keys,faces,reverse=reverse,
                            descent_floor=None if terminal is None else start[1]-1,
                            can_request=self.terrain._can_request,compile_leg=compile_leg,
                            expired=lambda: loop.time()>=deadline.when(),side_faces=side,
                            side_admissible=lambda selected,q: (
                                all(q.center!=prior.center for prior in cut.queries)
                                and len(cut.owners|selected|q.owners)<=4096
                            ),
                        )
                    else:
                        group = (end[axis]>>4)+step
                        anchor = list(start)
                        anchor[axis] = end[axis]
                        _,preview = _rolling_followup(tuple(anchor),goal,axis,group,step,cut.keys)
                        if not self.terrain._can_request(preview):
                            return result("frontier_terrain_unavailable")
                        route = _cold_frontier_route(rows,start,goal,preview)
                        if route is not None and route.cells[-1][axis]==end[axis]:
                            frames = compile_leg(route)
                            next_window = _rolling_followup(route.cells[-1],goal,axis,group,step,cut.keys)
                        else:
                            projected,pbounds = cut.projected_frontier(rows)
                            failure = "geometry_unproven"
                            for route in _signed_frontier_routes(
                                    projected,start,goal.position,pbounds,frozenset(preview.keys),
                                    excluded_heading=reverse,descent_floor=None if terminal is None else start[1]-1):
                                if loop.time()>=deadline.when():
                                    raise TimeoutError
                                dest=route.cells[-1]
                                followup = _rolling_followup(dest,goal,axis,group,step,cut.keys)
                                if not self.terrain._can_request(followup[1]) or not _rolling_frontier_exit(
                                        projected,dest,axis,step,followup[1]):
                                    continue
                                try:
                                    frames = compile_leg(route)
                                except NoDryMotion as error:
                                    failure = str(error)
                                    continue
                                next_window = followup
                                break
                            if next_window is None:
                                return result(f"frontier_{failure}")
                    if projected is not None:
                        rows = cut.promote_projection(projected,selected=(
                            _rolling_route_owners(route) if selected is None else selected))
                    if progress_only and (not current() or not selected<=cut.owners or self.wire._unapplied()):
                        return result(self._completion_reason(cut) if cut.reason else "frontier_scope_unavailable")
                    if next_window is None and not progress_only:
                        final_tick = self.wire.next_tick + len(frames)-1
                    for tick,frame in enumerate(frames,self.wire.next_tick):
                        delay = next_at-loop.time()
                        if delay>0:
                            await asyncio.sleep(delay)
                        if loop.time()>=deadline.when():
                            raise TimeoutError
                        await self.packets.send(frame.packet(p,tick),_navigation_wire=self.wire)
                        submitted += tick-start_tick>=_OPENING_NEUTRALS
                        next_at = loop.time()+TICK_PERIOD_NS/1_000_000_000
                    if forward_history is not None:
                        forward_history = forward_tail(forward_history,frames)
                    reason = self._completion_reason(cut)
                    if reason!="effect_unobserved":
                        return result(reason)
                    if progress_only:
                        return result("frontier_progress_effect_unobserved")
                    if next_window is None:
                        return result(reason, self._modeled_arrival(
                            goal, frames[-1], final_tick, reason, deadline.when()))
                    if self.wire.next_tick-start_tick>=ticks:
                        return result("frontier_input_budget")
                    terminal = frames[-1]
                    cursor = terminal._contact_tail
                    owners = route._continuation_owners
                    predecessor = None
                    if (cursor is not None and owners and owners<=cut.owners and forward_history is not None
                            and self.wire._neutral_boundary(p.encode(terminal.packet(p,self.wire.next_tick-1)))):
                        predecessor = cursor,self.wire.definite_auth_tick,owners
                    x,eye,z = terminal.position
                    start = int(x//1),round(eye-1.62),int(z//1)
                    if start!=route.cells[-1]:
                        return result("frontier_terminal_pose_unavailable")
                    end,query = next_window
                    neutral = p.encode(terminal.packet(p,self.wire.next_tick-1))
                    rows.update(await cut.add_cold(query,opening,deadline=deadline.when(),rolling_terminal=neutral))
        except TimeoutError:
            return result("navigation_timeout")
        except (NoDryRoute,NoDryMotion) as error:
            return result(str(error) if str(error).startswith("frontier_") else f"frontier_{error}")
        except _NavigationWireError as error:
            return result(self._wire_reason(error,cut))
        except ConnectionError:
            return result("navigation_transport_unavailable")
        except ValueError as error:
            return result((cut.reason if cut else self.terrain._closed) or str(error))
        finally:
            if cut is not None:
                cut.release_projection()
            self.wire.retire()

    async def _resume(self, goal, retained, *, ticks, timeout):
        terminal, rows, cut, completed_at = retained
        start_tick, final_tick = self.wire.next_tick, None

        def result(status, frames, *, reason, modeled_arrival=None):
            return self._result(status, frames, reason=reason, start_tick=start_tick, final_tick=final_tick,
                                modeled_arrival=modeled_arrival)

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
                reason = self._completion_reason(cut)
                modeled = self._modeled_arrival(goal, frames[-1], final_tick, reason, action_timeout.when())
                return result("unknown", submitted, reason=reason, modeled_arrival=modeled)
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
