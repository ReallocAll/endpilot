"""Pure proposed dynamic signed frontier. No reading or writing authority."""
from dataclasses import dataclass
from itertools import islice
from math import floor, isfinite
from typing import Callable

from ._navigation_motion import DryFrame, NoDryMotion, compile_dry_motion, compile_dry_resume, opening_reverse
from ._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute, dry_route_candidates
from ._navigation_sections import SectionQuery
from ._navigation_terrain import Cell, Rows, TerrainFit, TerrainRoles, fit_roles, fit_standing, signed_section, standing_box, rise_envelope, drop_phases

# Side rows a normal signed frontier can pre-register around its center.
_FRONTIER_SIDE_RADIUS = 3
_DIRECTIONS = ((0,0,1),(1,0,0),(0,0,-1),(-1,0,0))

def _distance(cell, goal_xz):
    return abs(cell[0]-goal_xz[0])+abs(cell[2]-goal_xz[1])

def _local_retreat_stance(start, stance, goal_xz):
    return (stance[1]==start[1]
            and 0<abs(stance[0]-start[0])+abs(stance[2]-start[2])<=_FRONTIER_SIDE_RADIUS
            and _distance(stance,goal_xz)>=_distance(start,goal_xz)>0)

@dataclass(frozen=True, slots=True)
class FrontierProposal:
    route: DryRoute
    frames: tuple[DryFrame, ...]
    dependencies: frozenset[Cell]
    next_query: SectionQuery
    outward: Cell

def _route_owners(route):
    owners=set()
    i=0
    drop=dict(route.proved_drop_runouts)
    while i+1<len(route.cells):
        a,b=route.cells[i:i+2]
        if a[1]==b[1]: owners.update(standing_box(a,b).owners); i+=1
        elif b[1]==a[1]+1: owners.update(rise_envelope(a,b).owners); i+=1
        else:
            n=drop[i]; stop=route.cells[i+n]
            for phase in drop_phases(a,b,stop): owners.update(phase.owners)
            i+=n
    return frozenset(owners)

def _next_query(stance, direction, rows, oldkeys, registered, allows):
    dx,_,dz=direction
    next_cell=(stance[0]+dx,stance[1],stance[2]+dz)
    roles=standing_box(stance,next_cell)
    missing=roles.owners-rows.keys()
    if not missing or any(signed_section(p) in oldkeys for p in missing):
        return None
    present=roles.owners-missing
    if fit_roles(TerrainRoles(present,roles.support&present,roles.body&present),rows) is not TerrainFit.CLEAR:
        return None
    # Scope extends along the chosen face of the next signed stripe. This is
    # a bounded observation request, not a proof that any far stance is clear.
    axis=0 if dx else 2
    d=dx or dz
    # The first unknown halo owner lies one cell ahead of the next stance.
    # At a signed edge, next_cell can still belong to the retained section.
    ahead_key=(next_cell[axis]+d)>>4
    edge=16*ahead_key+(14 if d>0 else 1)
    far=(*stance[:axis],edge,*stance[axis+1:])
    if (edge-stance[axis])*d<=0:
        return None
    area=standing_box(stance,far).owners
    # Never reacquire an old signed key; even an omitted old owner cannot be
    # reconstructed from a later query. The existing-side area must be clean.
    old=frozenset(p for p in area if signed_section(p) in oldkeys)
    if not old<=rows.keys():
        return None
    owners=area-old
    if not missing<=owners or len(registered|owners)>4096:
        return None
    try: query=SectionQuery(owners)
    except ValueError: return None
    if not oldkeys.isdisjoint(query.keys) or not allows(query):
        return None
    # Optional owner fringe in the very same forthcoming signed group.
    # Old rows remain immutable and no extra signed key is admitted. Expand
    # symmetrically and only if the action-wide budget permits the whole ring.
    across=2-axis
    keys=set(query.keys)
    expanded=frozenset((*pos[:across],coord,*pos[across+1:])
                       for pos in owners for coord in range(stance[across]-_FRONTIER_SIDE_RADIUS,stance[across]+_FRONTIER_SIDE_RADIUS+1)
                       if signed_section((*pos[:across],coord,*pos[across+1:])) in keys)
    expanded=owners|expanded
    expanded |= frozenset((x,yy,z) for x,y,z in expanded
                          for yy in range(max(-64,stance[1]-3),min(319,stance[1]+4)+1)
                          if signed_section((x,yy,z)) in keys)
    if len(registered|expanded)<=4096:
        query=SectionQuery(expanded)
    return query, frozenset(present)

def _options(stance, rows, oldkeys, registered, allows, goal_xz):
    for dx,dy,dz in _DIRECTIONS:
        next_cell = (stance[0]+dx,stance[1],stance[2]+dz)
        if _distance(next_cell,goal_xz) >= _distance(stance,goal_xz):
            continue
        if q:=_next_query(stance,(dx,dy,dz),rows,oldkeys,registered,allows):
            yield (dx,dy,dz),*q


def has_local_retreat_scope(rows, reads, allows, goal_xz, start, *, visited, budget):
    """Cheap bounded admission; no A* or additional signed permissions."""
    oldkeys = {key for query in reads for key in query.keys}
    registered = frozenset().union(*(query.owners for query in reads))
    y=start[1]
    for dx in range(-_FRONTIER_SIDE_RADIUS,_FRONTIER_SIDE_RADIUS+1):
        for dz in range(-_FRONTIER_SIDE_RADIUS,_FRONTIER_SIDE_RADIUS+1):
            candidate=(start[0]+dx,y,start[2]+dz)
            if candidate in visited or candidate not in rows or not _local_retreat_stance(start,candidate,goal_xz):
                continue
            budget.spend()
            if next(_options(candidate,rows,oldkeys,registered,allows,goal_xz),None):
                return True
    return False


def propose_frontier(rows: Rows, reads: tuple[SectionQuery,...], allows: Callable[[SectionQuery],bool],
                     goal_xz: tuple[int,int], start: Cell, ready, look, *,
                     visited: frozenset[Cell], budget: DryWorkBudget, remaining_frames: int,
                     remaining_ns: int, terminal: DryFrame|None=None, forward_history: tuple[float,...]=(),
                     stage_cap: int=5, resume_drop: bool=False,
                     strict_refusal: bool=False, retreat: bool=False) -> FrontierProposal:
    """Bounded selection of a reachable neutral cut; never complete a global goal."""
    if (not reads or type(stage_cap) is not int or not 1<=stage_cap<=5 or len(reads)>=stage_cap
            or type(remaining_frames) is not int or not 1<remaining_frames
            or type(remaining_ns) is not int or remaining_ns<=0):
        raise NoDryRoute("frontier_budget")
    if resume_drop and (terminal is None or start[1] <= -63):
        raise NoDryRoute("frontier_drop_unavailable")
    if retreat and (terminal is None or resume_drop):
        raise NoDryRoute("frontier_retreat_unavailable")
    oldkeys=set(); registered=frozenset()
    for query in reads:
        if not oldkeys.isdisjoint(query.keys) or not allows(query):
            raise NoDryRoute("frontier_scope_unavailable")
        oldkeys.update(query.keys); registered|=query.owners
    if len(registered)>4096 or not rows or not rows.keys()<=registered:
        raise NoDryRoute("frontier_scope_unavailable")
    if not budget.remaining:
        raise NoDryRoute("planning_budget")
    if fit_standing(start,start,rows) is not TerrainFit.CLEAR:
        raise NoDryRoute("frontier_geometry_unproven")
    if terminal is None:
        if tuple(ready[::2])!=(start[0]+.5,start[2]+.5) or abs(ready[1]-1.62-start[1])>2**-14:
            raise NoDryRoute("frontier_opening_unavailable")
    else:
        look=terminal.look
    def distance(c): return _distance(c,goal_xz)
    initial_distance=distance(start)
    if not initial_distance:
        raise NoDryRoute("local_goal_not_frontier")
    if resume_drop:
        ys = (start[1] - 1,)
    elif terminal is None:
        ys = range(max(-63, start[1] - 2), min(317, start[1] + 2) + 1)
    else:
        ys = (start[1],)
    def eligible(c):
        if c in visited or not distance(c):
            return False
        if not retreat:
            return distance(c)<initial_distance
        # One local, level exploration handoff. Never jump back to a
        # remote frontier or turn this into an intermediate goal.
        return _local_retreat_stance(start,c,goal_xz)

    attempts=searches=0
    motion_refusal = None

    def search(rows, heights):
        nonlocal attempts, searches, motion_refusal
        # Candidate enumeration is bounded by the existing 4096 registered
        # owners; search work and compiler attempts are separately bounded.
        points=sorted((p for p in rows if p[1] in heights and eligible(p)),
                      key=lambda p:(distance(p),abs(p[1]-start[1]),p))
        bounds=(min(p[0] for p in rows)+1,min(p[2] for p in rows)+1,
                max(p[0] for p in rows)-1,max(p[2] for p in rows)-1)
        for stance in points:
            # A candidate standing proof can be checked before consuming A*
            # work. Charge each point examined to the shared budget as well.
            budget.spend()
            if fit_standing(stance,stance,rows) is not TerrainFit.CLEAR:
                continue
            option=next(_options(stance,rows,oldkeys,registered,allows,goal_xz),None)
            if option is None:
                continue
            searches+=1
            if searches>8 or attempts>=3:
                raise NoDryRoute("frontier_candidate_budget")
            band=(min(start[1],stance[1]),max(start[1],stance[1])) if start[1]!=stance[1] else None
            try:
                for route in islice(dry_route_candidates(rows,start,stance,bounds,excluded_heading=opening_reverse(look),
                                                          height_bounds=band,work_budget=budget),min(2,3-attempts)):
                    attempts+=1
                    try:
                        limit=min(160,remaining_frames-1,remaining_ns//50_000_000-1)
                        frames=(compile_dry_motion(route,ready,look,max_frames=limit) if terminal is None
                                else compile_dry_resume(route,terminal,max_frames=limit,forward_history=forward_history))
                    except NoDryMotion as error:
                        motion_refusal = motion_refusal or error
                        continue
                    if not frames or frames[-1].effort or frames[-1].jump_edge or frames[-1].delta!=(0.,0.,0.):
                        continue
                    deps=_route_owners(route)
                    if not deps<=rows.keys():
                        continue
                    d,q,known=option
                    return FrontierProposal(route,frames,deps|known,q,d)
            except NoDryRoute as error:
                if str(error)=="planning_budget": raise
        return None

    fringe = reads[0].opening_fringe if terminal is None and len(reads)==1 else frozenset()
    if fringe & rows.keys():
        primary = {pos: row for pos, row in rows.items() if pos not in fringe}
        accepted = search(primary,ys)
        if accepted is not None:
            return accepted
        # Keep successful ordinary opening choices. A wider *level* detour
        # may be considered only after genuine geometry exhaustion, using
        # the remaining original candidate and route-work budget.
        if motion_refusal is None and searches<8 and attempts<3:
            accepted = search(rows,(start[1],))
    else:
        accepted = search(rows,ys)
    if accepted is not None:
        return accepted
    # A caller considering another height must distinguish geometry
    # exhaustion from an existing route that could not compile.
    if strict_refusal and motion_refusal is not None:
        raise motion_refusal
    failure=NoDryRoute("frontier_geometry_unproven")
    # The independent per-cut search/compile limits remain available to an
    # exploration only if neither strict pass spent any of them.
    failure.no_signed_candidate = searches==0
    raise failure

@dataclass(frozen=True, slots=True)
class InitialFrontier:
    start: Cell
    query: SectionQuery
    required_owners: frozenset[Cell]


def initial_frontier(ready, look, goal_xz: tuple[int, int]) -> InitialFrontier:
    """A non-axial opening cut with exact known owner scope, not an endpoint.

    The caller must first fail ordinary scope construction and then wait for
    original publication of this exact group before submitting its request.
    """
    if not all(map(isfinite, ready)):
        raise NoDryRoute("original_stance_unavailable")
    x, eye, z = ready
    start = floor(x), round(eye - 1.62), floor(z)
    if (not -62 <= start[1] <= 317 or (x, z) != (start[0] + .5, start[2] + .5)
            or abs(eye - 1.62 - start[1]) > 2**-14
            or any(type(v) is not int or not -2**30 <= v < 2**30 for v in goal_xz)
            or start[0] == goal_xz[0] or start[2] == goal_xz[1]):
        raise NoDryRoute("frontier_opening_unavailable")
    opening_reverse(look)
    required = standing_box(start, start).owners
    keys = {signed_section(p) for p in required}
    axes = sorted((0, 2), key=lambda axis: -abs(goal_xz[axis // 2] - start[axis]))
    for axis in axes:
        across = 2 - axis
        step = 1 if goal_xz[axis // 2] > start[axis] else -1
        edge = (max(k[axis] for k in keys) * 16 + 14 if step > 0
                else min(k[axis] for k in keys) * 16 + 1)
        if (edge - start[axis]) * step <= 0:
            continue
        far = (*start[:axis], edge, *start[axis + 1:])
        base = standing_box(start, far).owners
        owners = frozenset((*p[:across], side, *p[across + 1:])
                           for p in base
                           for side in range(start[across] - _FRONTIER_SIDE_RADIUS, start[across] + _FRONTIER_SIDE_RADIUS + 1)
                           if signed_section((*p[:across], side, *p[across + 1:])) in keys)
        if not required <= owners:
            continue
        # Keep optional height rows within the same original signed group.
        expanded = owners | frozenset((a, h, c) for a, _, c in owners
                                      for h in range(max(-64, start[1] - 3),
                                                     min(319, start[1] + 4) + 1)
                                      if signed_section((a, h, c)) in keys)
        # A new cut must have room under the action cap for its prospective
        # continuation; do not consume all owners to read optional height.
        if len(expanded) < 4096:
            owners = expanded
        # Reserve one additional standing-height owner ring on each side
        # before the original request enters the link. A three-cell
        # lateral detour needs the fourth cell for its complete owner halo.
        # Keep exactly the same signed section keys and vertical roles.
        shoulders = frozenset((*p[:across], side, *p[across+1:])
                              for p in base
                              for side in (start[across] - _FRONTIER_SIDE_RADIUS - 1, start[across] + _FRONTIER_SIDE_RADIUS + 1)
                              if signed_section((*p[:across], side, *p[across+1:])) in keys)
        fringe = shoulders-owners if len(owners | shoulders)<4096 else frozenset()
        try:
            query = SectionQuery(owners|fringe,fringe)
        except ValueError:
            continue
        if set(query.keys) == keys and len(query.owners) < 4096:
            return InitialFrontier(start, query, required)
    raise NoDryRoute("frontier_opening_scope_unavailable")


@dataclass(frozen=True, slots=True)
class LocalFinish:
    route: DryRoute
    frames: tuple[DryFrame, ...]
    dependencies: frozenset[Cell]


def finish_frontier(rows: Rows, goal_xz: tuple[int, int], start: Cell, ready, look, *,
                    terminal: DryFrame | None, forward_history: tuple[float, ...],
                    budget: DryWorkBudget, max_frames: int,
                    resume_drop: bool = False) -> LocalFinish | None:
    """Try an exact caller XZ goal only inside the current proved view."""
    if not rows or goal_xz == start[::2]:
        return None
    if terminal is not None:
        look = terminal.look
    bounds = (min(p[0] for p in rows) + 1, min(p[2] for p in rows) + 1,
              max(p[0] for p in rows) - 1, max(p[2] for p in rows) - 1)
    if not (bounds[0] <= goal_xz[0] <= bounds[2] and bounds[1] <= goal_xz[1] <= bounds[3]):
        return None
    if resume_drop and (terminal is None or start[1] <= -63):
        raise NoDryRoute("frontier_drop_unavailable")
    if resume_drop:
        heights = (start[1] - 1,)
    elif terminal is not None:
        heights = (start[1],)
    else:
        heights = (start[1], start[1] - 1, start[1] + 1, start[1] - 2, start[1] + 2)
    attempts = 0
    refusal = None
    for y in heights:
        if not -63 <= y <= 317 or attempts >= 3:
            continue
        target = goal_xz[0], y, goal_xz[1]
        if fit_standing(target, target, rows) is not TerrainFit.CLEAR:
            continue
        band = None if y == start[1] else (min(y, start[1]), max(y, start[1]))
        try:
            candidates = dry_route_candidates(rows, start, target, bounds,
                                               excluded_heading=opening_reverse(look),
                                               height_bounds=band, work_budget=budget)
            for route in islice(candidates, min(2, 3 - attempts)):
                attempts += 1
                try:
                    frames = (compile_dry_motion(route, ready, look, max_frames=max_frames)
                              if terminal is None else compile_dry_resume(
                                  route, terminal, max_frames=max_frames,
                                  forward_history=forward_history))
                except NoDryMotion as error:
                    refusal = refusal or error
                    continue
                deps = _route_owners(route)
                if deps <= rows.keys():
                    return LocalFinish(route, frames, deps)
        except NoDryRoute as error:
            if str(error) == "planning_budget":
                raise
    if refusal is not None:
        raise refusal
    return None
