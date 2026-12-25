"""Pure proposed dynamic signed frontier. No reading or writing authority."""
from dataclasses import dataclass, replace
from itertools import islice
from math import floor, isfinite
from typing import Callable

from ._navigation_motion import DryFrame, NoDryMotion, compile_dry_motion, compile_dry_resume, opening_reverse
from ._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute, dry_route_candidates
from ._navigation_sections import SectionQuery
from ._navigation_sand import UnprovedSand, prove_sand_backing, sand_route_dependencies, centered_backing_scope, PhaseRouteProof
from .navigation import NavigationFrontierSummary, NavigationPlanFailure, NearXZGoal
from ._navigation_terrain import Cell, Rows, TerrainFit, TerrainRoles, RegisteredHalo, fit_roles, fit_standing, signed_section, standing_box, rise_envelope, drop_phases, drop_role_specs

@dataclass(frozen=True, slots=True)
class FrontierProposal:
    route: DryRoute
    frames: tuple[DryFrame, ...]
    dependencies: frozenset[Cell]
    next_query: SectionQuery
    outward: Cell
    next_required: frozenset[Cell] = frozenset()

def _route_phase_specs(route):
    i=0
    drop=dict(route.proved_drop_runouts)
    while i+1<len(route.cells):
        a,b=route.cells[i:i+2]
        axis = 0 if a[0]!=b[0] else 2
        if a[1]==b[1]:
            yield standing_box(a,b),None,None
            i+=1
        elif b[1]==a[1]+1:
            yield rise_envelope(a,b),frozenset((a,b)),axis
            i+=1
        else:
            n=drop[i]; stop=route.cells[i+n]
            for role,dry in drop_role_specs(a,b,stop):
                yield role,dry,axis
            i+=n


def _route_phases(route):
    return (spec[0] for spec in _route_phase_specs(route))


def _route_owners(route):
    return frozenset().union(*(phase.owners for phase in _route_phases(route)))

def _next_query(stance, direction, rows, oldkeys, registered, allows, *, backing=None, turn=None):
    dx,_,dz=direction
    next_cell=(stance[0]+dx,stance[1],stance[2]+dz)
    roles=standing_box(stance,next_cell)
    missing=roles.owners-rows.keys()
    if not missing or any(signed_section(p) in oldkeys for p in missing):
        return None
    present=roles.owners-missing
    known_roles = TerrainRoles(present, roles.support & present, roles.body & present)
    proof = None
    if backing is not None:
        try:
            proof = prove_sand_backing(known_roles, rows, registered=backing)
        except UnprovedSand:
            return None
    if fit_roles(known_roles, rows, _sand_backing=proof) is not TerrainFit.CLEAR:
        return None
    query = _cold_scope(stance, direction, roles.owners, rows, oldkeys, registered, allows, turn=turn)
    if query is not None:
        return query, frozenset(present) | (proof.dependencies if proof is not None else frozenset())
    return None

def _turn_band(lip, direction, goal, height):
    """A bounded regional elbow owner box, not a route or a new signed key."""
    if type(goal) is not NearXZGoal:
        return frozenset()
    axis = 0 if direction[0] else 2
    step = direction[axis]
    target = (goal.position[0], height, goal.position[1])
    if ((target[axis] >> 4) != (lip[axis] >> 4) + step
            or abs(target[2-axis] - lip[2-axis]) > 15
            or abs(target[2-axis] - lip[2-axis]) <= 4):
        return frozenset()
    x0,x1=sorted((lip[0],target[0]))
    z0,z1=sorted((lip[2],target[2]))
    return frozenset((x,y,z) for x in range(x0-1,x1+2)
                     for z in range(z0-1,z1+2)
                     for y in range(max(-64,height-3),min(319,height+2)+1))

def _cold_scope(stance, direction, required, rows, oldkeys, registered, allows, *, height=None, turn=None):
    # Scope extends along the chosen face of the next signed stripe. This is
    # a bounded observation request, not a proof that any far stance is clear.
    dx,_,dz=direction
    axis=0 if dx else 2
    d=dx or dz
    # The first unknown halo owner lies one cell ahead of the next stance.
    # At a signed edge, next_cell can still belong to the retained section.
    ahead_key=(stance[axis]+2*d)>>4
    edge=16*ahead_key+(14 if d>0 else 1)
    base = stance if height is None else (stance[0],height,stance[2])
    far=(*base[:axis],edge,*base[axis+1:])
    if (edge-stance[axis])*d<=0:
        return None
    area=standing_box(base,far).owners | required
    # Never reacquire an old signed key; even an omitted old owner cannot be
    # reconstructed from a later query. The existing-side area must be clean.
    old=frozenset(p for p in area if signed_section(p) in oldkeys)
    if not old<=rows.keys():
        return None
    owners=area-old
    if not (required - rows.keys()) <= owners or len(registered|owners)>4096:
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
                       for pos in owners for coord in range(stance[across]-3,stance[across]+4)
                       if signed_section((*pos[:across],coord,*pos[across+1:])) in keys)
    expanded=owners|expanded
    expanded |= frozenset((x,yy,z) for x,y,z in expanded
                          for yy in range(max(-64,stance[1]-3),min(319,stance[1]+4)+1)
                          if signed_section((x,yy,z)) in keys)
    if len(registered|expanded)<=4096:
        query=SectionQuery(expanded)
    if turn is not None and len({key[1] for key in oldkeys | set(query.keys)}) == 1:
        goal, opening_height = turn
        band = _turn_band(stance,direction,goal,opening_height)
        old_band = frozenset(p for p in band if signed_section(p) in oldkeys)
        new_band = band-old_band
        # Never add a new signed key for the elbow or reacquire an old one.
        if (band and old_band <= registered and new_band
                and {signed_section(p) for p in new_band} <= set(query.keys)
                and len(registered|query.owners|new_band) <= 4096-896):
            extra = new_band-query.owners
            if extra:
                query = SectionQuery(query.owners|extra)
    return query

def _next_drop_query(lip, direction, rows, oldkeys, registered, allows, *, turn=None):
    """Ask for a cold runway, never for movement beyond the proved lip."""
    x,y,z=lip
    if y <= -63:
        return None
    dx,_,dz=direction
    landing=(x+dx,y-1,z+dz)
    runway=(x+2*dx,y-1,z+2*dz)
    landing_roles=standing_box(landing,landing)
    # The lower first contact is observed, not guessed from missing upper support.
    if not (landing_roles.support | landing_roles.body) <= rows.keys():
        return None
    top,bottom,transit,coast=drop_phases(lip,landing,runway)
    required=frozenset().union(*(phase.owners for phase in (top,bottom,transit,coast)))
    missing=required-rows.keys()
    if not missing or any(signed_section(p) in oldkeys for p in missing):
        return None
    # Project only to decide which normally published rows to ask for. The
    # next movement must still pass the original full drop phase fitters.
    for roles,dry_body in ((top,frozenset()),(bottom,None),
                           (transit,transit.body & bottom.body),(coast,frozenset())):
        present=roles.owners & rows.keys()
        known=TerrainRoles(present, roles.support & present, roles.body & present)
        if fit_roles(known,rows,dry_body=dry_body) is not TerrainFit.CLEAR:
            return None
    query=_cold_scope(lip,direction,required,rows,oldkeys,registered,allows,height=y-1,turn=turn)
    if query is None:
        return None
    return query, required-missing, missing

def _with_plan_failure(error, stage, phase, cause, role=None, position=None, *, frontier=None):
    error.plan_failure = NavigationPlanFailure(stage, phase, cause, role, position, frontier=frontier)
    return error


def _stance_failure(start, rows, fit, stage, phase):
    roles = standing_box(start, start)
    missing = roles.owners - rows.keys()
    error = NoDryRoute("frontier_geometry_unproven")
    for role, cells in (("support", roles.support), ("body", roles.body),
                        ("halo", roles.owners - roles.support - roles.body)):
        if missing & cells:
            return _with_plan_failure(error, stage, phase, "missing_observation", role)
    if fit is TerrainFit.BLOCKED:
        # With complete rows and an established BLOCKED result, one
        # failing required support/body cell is an observed blocker.
        for role, cells in (("support", roles.support), ("body", roles.body)):
            for pos in sorted(cells):
                one = frozenset((pos,))
                required = TerrainRoles(one, one & roles.support, one & roles.body)
                if fit_roles(required, rows) is TerrainFit.BLOCKED:
                    return _with_plan_failure(error, stage, phase, "stance_blocked", role, pos)
        return _with_plan_failure(error, stage, phase, "stance_blocked")
    # Repeat only the failed stance proof, retaining the full roles. In
    # particular, the exterior-water test depends on support and body together.
    unproven = set()
    if fit_roles(roles, rows, _unproven=unproven) is TerrainFit.UNKNOWN:
        for role, cells in (("support", roles.support), ("body", roles.body),
                            ("halo", roles.owners - roles.support - roles.body)):
            if candidates := unproven & cells:
                return _with_plan_failure(error, stage, phase, "stance_unproven", role, min(candidates))
    return _with_plan_failure(error, stage, phase, "stance_unproven")


def _goal_progress(goal: tuple[int, int] | NearXZGoal, cell: Cell) -> int:
    """Zero inside the model goal; otherwise retain the center-directed ordering."""
    if type(goal) is NearXZGoal:
        if goal._contains_column(cell[::2]):
            return 0
        goal = goal.position
    return abs(cell[0] - goal[0]) + abs(cell[2] - goal[1])


def propose_frontier(rows: Rows, reads: tuple[SectionQuery,...], allows: Callable[[SectionQuery],bool],
                     goal_xz: tuple[int,int] | NearXZGoal, start: Cell, ready, look, *,
                     visited: frozenset[Cell], budget: DryWorkBudget, remaining_frames: int,
                     remaining_ns: int, terminal: DryFrame|None=None, forward_history: tuple[float,...]=(),
                     stage_cap: int=5, resume_drop: bool=False,
                     strict_refusal: bool=False, backing: RegisteredHalo | None = None,
                     optional_backing: frozenset[Cell] = frozenset(),
                     higher_rows: Rows | None = None) -> FrontierProposal:
    """Bounded selection of a reachable neutral cut; never complete a global goal."""
    if (not reads or type(stage_cap) is not int or not 1<=stage_cap<=5 or len(reads)>=stage_cap
            or type(remaining_frames) is not int or not 1<remaining_frames
            or type(remaining_ns) is not int or remaining_ns<=0):
        raise NoDryRoute("frontier_budget")
    if backing is not None and resume_drop:
        raise NoDryRoute("frontier_geometry_unproven")
    if resume_drop and (terminal is None or start[1] <= -63):
        raise NoDryRoute("frontier_drop_unavailable")
    oldkeys=set(); registered=frozenset()
    for query in reads:
        if not oldkeys.isdisjoint(query.keys) or not allows(query):
            raise NoDryRoute("frontier_scope_unavailable")
        oldkeys.update(query.keys); registered|=query.owners
    if (len(registered)>4096 or not rows or not rows.keys()<=registered
            or not optional_backing <= registered or optional_backing & rows.keys()):
        raise NoDryRoute("frontier_scope_unavailable")
    if higher_rows is not None and (terminal is not None or len(reads) != 1
            or backing is not None or resume_drop or type(goal_xz) is not NearXZGoal
            or not higher_rows.keys() <= registered
            or any(higher_rows.get(pos) != row for pos, row in rows.items())):
        raise NoDryRoute("frontier_scope_unavailable")
    if not budget.remaining:
        raise NoDryRoute("planning_budget")
    stage = len(reads) - 1
    if backing is not None and backing != RegisteredHalo.from_owners(
            registered, ordinary_sand_support=backing.ordinary_sand_support):
        raise NoDryRoute("frontier_scope_unavailable")
    opening_fit = fit_standing(start,start,rows, sand_registered=backing)
    if opening_fit is not TerrainFit.CLEAR:
        phase = "opening_stance" if terminal is None else "handoff_stance"
        raise _stance_failure(start, rows, opening_fit, stage, phase)
    if terminal is None:
        if tuple(ready[::2])!=(start[0]+.5,start[2]+.5) or abs(ready[1]-1.62-start[1])>2**-14:
            raise NoDryRoute("frontier_opening_unavailable")
    else:
        look=terminal.look
    def distance(c): return _goal_progress(goal_xz, c)
    initial_distance=distance(start)
    if not initial_distance:
        raise NoDryRoute("local_goal_not_frontier")
    if backing is not None:
        ys = (start[1],)
    elif resume_drop:
        ys = (start[1] - 1,)
    elif terminal is None:
        ys = range(max(-63, start[1] - 2), min(317, start[1] + 2) + 1)
    else:
        ys = (start[1],)
    attempts=searches=0
    motion_refusal = None
    motion_unfinished = False
    settled_candidate = None
    other_motion_refusal = False
    known_no_routes = 0
    examined = stance_unknown = stance_blocked = no_next_scope = 0
    lower_cuts = {}
    collect_lower = (terminal is None and type(goal_xz) is NearXZGoal and backing is None)
    turn = (goal_xz, start[1]) if collect_lower else None

    def search(rows, heights, *, multi_rise=False, centered=False, lower_cut=None):
        nonlocal attempts, searches, motion_refusal, motion_unfinished, known_no_routes
        nonlocal examined, stance_unknown, stance_blocked, no_next_scope
        nonlocal settled_candidate, other_motion_refusal
        # Candidate enumeration is bounded by the existing 4096 registered
        # owners; search work and compiler attempts are separately bounded.
        points=([lower_cut[0]] if lower_cut is not None else
                sorted((p for p in rows if p[1] in heights and 0<distance(p)<initial_distance and p not in visited),
                       key=lambda p:(distance(p),abs(p[1]-start[1]),p)))
        bounds=(min(p[0] for p in rows)+1,min(p[2] for p in rows)+1,
                max(p[0] for p in rows)-1,max(p[2] for p in rows)-1)
        for stance in points:
            # A candidate standing proof can be checked before consuming A*
            # work. Charge each point examined to the shared budget as well.
            budget.spend()
            examined += 1
            fit = fit_standing(stance, stance, rows, sand_registered=backing)
            if fit is not TerrainFit.CLEAR:
                if fit is TerrainFit.UNKNOWN:
                    stance_unknown += 1
                else:
                    stance_blocked += 1
                continue
            if lower_cut is not None:
                options=[lower_cut[1]]
            else:
                directions=tuple((dx,0,dz) for dx,dz in ((0,1),(1,0),(0,-1),(-1,0))
                                 if distance((stance[0]+dx,stance[1],stance[2]+dz))<distance(stance))
                options=[(d,*q,frozenset()) for d in directions
                         if (q:=_next_query(stance,d,rows,oldkeys,registered,allows,backing=backing,turn=turn))]
                if not options:
                    if collect_lower and not multi_rise and stance not in lower_cuts and len(lower_cuts)<3:
                        for d in directions:
                            if q:=_next_drop_query(stance,d,rows,oldkeys,registered,allows,turn=turn):
                                lower_cuts[stance]=(rows,(d,*q))
                                break
                    no_next_scope += 1
                    continue
            searches+=1
            if searches>8 or attempts>=3:
                error = NoDryRoute("frontier_candidate_budget")
                if motion_refusal is not None or motion_unfinished:
                    _with_plan_failure(error, stage, "motion_compile", "candidate_refused")
                raise error
            band=(min(start[1],stance[1]),max(start[1],stance[1])) if start[1]!=stance[1] else None
            try:
                for route in islice(dry_route_candidates(rows,start,stance,bounds,excluded_heading=opening_reverse(look),
                                                          height_bounds=band,work_budget=budget,
                                                          ordinary_multi_rise=multi_rise,
                                                          allow_centered_rise=centered,
                                                          sand_registered=backing),min(2,3-attempts)):
                    attempts+=1
                    if backing is not None:
                        try:
                            deps = sand_route_dependencies(route.cells, rows, registered=backing)
                        except UnprovedSand:
                            continue
                        route = replace(route, sand_dependencies=deps)
                    try:
                        limit=min(160,remaining_frames-1,remaining_ns//50_000_000-1)
                        # Reuse the existing settled rise profile only on an
                        # ordinary ascending original opening, not a resume.
                        settled = (terminal is None and stage == 0 and backing is None and not resume_drop
                                   and not route.sand_dependencies and not centered and not multi_rise
                                   and route.cells[-1][1] - route.cells[0][1] >= 2
                                   and all(b[1] - a[1] in (0, 1) for a, b in zip(route.cells, route.cells[1:])))
                        frames=(compile_dry_motion(route,ready,look,max_frames=limit,
                                                   allow_centered_rise=centered, allow_settled_rise=settled) if terminal is None
                                else compile_dry_resume(route,terminal,max_frames=limit,forward_history=forward_history))
                    except NoDryMotion as error:
                        motion_refusal = motion_refusal or error
                        if (centered and multi_rise and terminal is None and backing is None
                                and higher_rows is not None and str(error) == "no calibrated rise launch"):
                            if settled_candidate is None:
                                settled_candidate = route, limit, rows, options[0]
                        else:
                            other_motion_refusal = True
                        continue
                    if not frames or frames[-1].effort or frames[-1].jump_edge or frames[-1].delta!=(0.,0.,0.):
                        motion_unfinished = True
                        continue
                    deps=_route_owners(route) | route.sand_dependencies
                    if not deps<=rows.keys():
                        continue
                    d,q,known,required=options[0]
                    if backing is not None and not route.sand_dependencies and known <= standing_box(stance, tuple(a+b for a,b in zip(stance,d,strict=True))).owners:
                        continue
                    return FrontierProposal(route,frames,deps|known,q,d,required)
            except NoDryRoute as error:
                if str(error)=="planning_budget": raise
                if str(error)=="ordinary_plan_unavailable":
                    known_no_routes += 1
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
    if (higher_rows is not None and motion_refusal is None and not motion_unfinished
            and searches < 8 and attempts < 3 and budget.remaining):
        # Ordinary and fringe candidates retain their original ordering and
        # budget. Only a complete raised opening can select a higher cut.
        high = max(pos[1] for pos in higher_rows) - 2
        accepted = search(higher_rows, range(start[1] + 3, high + 1), multi_rise=True)
        if accepted is not None:
            return accepted
        if (motion_refusal is None and not motion_unfinished
                and searches < 8 and attempts < 3 and budget.remaining):
            # Compose a centered first rise only after ordinary exhaustion.
            # Preserve the same search counters, budget and signed view.
            accepted = search(higher_rows, range(start[1] + 3, high + 1), multi_rise=True, centered=True)
            if accepted is not None:
                return accepted
    if (settled_candidate is not None and not other_motion_refusal and not motion_unfinished
            and searches < 8 and attempts < 3 and budget.remaining):
        # Recompile one already charged centered route after ordinary
        # candidates exhaust. Neither search nor next-read proof is renewed.
        route, limit, clean, (d, q, known, _) = settled_candidate
        attempts += 1
        try:
            frames = compile_dry_motion(route, ready, look, max_frames=limit,
                                        allow_centered_rise=True, allow_settled_rise=True)
        except NoDryMotion as error:
            raise _with_plan_failure(error, stage, "motion_compile", "candidate_refused")
        deps = _route_owners(route)
        if (frames and not frames[-1].effort and not frames[-1].jump_edge
                and frames[-1].delta == (0.,0.,0.) and deps | known <= clean.keys()
                and set(q.keys).isdisjoint(oldkeys) and allows(q)):
            return FrontierProposal(route, frames, deps | known, q, d)
    if motion_refusal is None and not motion_unfinished and searches < 8 and attempts < 3:
        # Preserve every incumbent continuation. On geometry exhaustion a
        # lower observed first contact may anchor a distinct passive cut.
        for stance,(view,option) in lower_cuts.items():
            if not budget.remaining or searches >= 8 or attempts >= 3:
                break
            accepted=search(view,(),lower_cut=(stance,option))
            if accepted is not None:
                return accepted
    # A caller considering another height must distinguish geometry
    # exhaustion from an existing route that could not compile.
    if strict_refusal and motion_refusal is not None:
        raise _with_plan_failure(motion_refusal, stage, "motion_compile", "candidate_refused")
    error = NoDryRoute("frontier_geometry_unproven")
    if motion_refusal is not None or motion_unfinished:
        raise _with_plan_failure(error, stage, "motion_compile", "candidate_refused")
    ordinary_registered = registered - optional_backing
    cause = ("no_route_in_observed_window" if not attempts and searches
             and searches == known_no_routes and ordinary_registered <= rows.keys() else "geometry_unproven")
    summary = NavigationFrontierSummary(examined, stance_unknown, stance_blocked, no_next_scope,
                                        searches, known_no_routes, len(ordinary_registered) - len(rows))
    raise _with_plan_failure(error, stage, "frontier_search", cause, frontier=summary)

@dataclass(frozen=True, slots=True)
class InitialFrontier:
    start: Cell
    query: SectionQuery
    required_owners: frozenset[Cell]
    higher_owners: frozenset[Cell] = frozenset()
    near_finish_owners: frozenset[Cell] = frozenset()
    near_finish_column: tuple[int, int] | None = None
    turn_owners: frozenset[Cell] = frozenset()


def initial_frontier(ready, look, goal_xz: tuple[int, int] | NearXZGoal) -> InitialFrontier:
    """A non-axial opening cut with exact known owner scope, not an endpoint.

    The caller must first fail ordinary scope construction and then wait for
    original publication of this exact group before submitting its request.
    """
    if not all(map(isfinite, ready)):
        raise NoDryRoute("original_stance_unavailable")
    x, eye, z = ready
    start = floor(x), round(eye - 1.62), floor(z)
    region = goal_xz if type(goal_xz) is NearXZGoal else None
    if region is not None:
        goal_xz = region.position
    if (not -62 <= start[1] <= 317 or (x, z) != (start[0] + .5, start[2] + .5)
            or abs(eye - 1.62 - start[1]) > 2**-14
            or any(type(v) is not int or not -2**30 <= v < 2**30 for v in goal_xz)):
        raise NoDryRoute("frontier_opening_unavailable")
    if region is not None and _goal_progress(region, start) == 0:
        raise NoDryRoute("near_goal_stance_unobserved")
    if start[0] == goal_xz[0] or start[2] == goal_xz[1]:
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
                           for side in range(start[across] - 3, start[across] + 4)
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
                              for side in (start[across] - 4, start[across] + 4)
                              if signed_section((*p[:across], side, *p[across+1:])) in keys)
        fringe = shoulders-owners if len(owners | shoulders)<4096 else frozenset()
        try:
            query = SectionQuery(owners|fringe,fringe)
        except ValueError:
            continue
        if set(query.keys) == keys and len(query.owners) < 4096:
            higher = frozenset()
            # The immediate next stripe can reuse the existing neutral cut.
            # Keep enough of the action cap for three standard continuation
            # windows, and never introduce another signed section at opening.
            # edge is two cells inside the original stripe; move past its
            # outermost cell to identify the adjacent stripe.
            adjacent = (edge >> 4) + step
            if (region is not None and goal_xz[axis // 2] >> 4 == adjacent
                    and goal_xz[across // 2] >> 4 in {k[across] for k in keys}):
                xy = {(a, c) for a, _, c in owners}
                for height in range(start[1] + 5, 320):
                    plane = frozenset((a, height, c) for a, c in xy)
                    if (not {signed_section(p) for p in plane} <= keys
                            or len(query.owners | higher | plane) > 4096 - 3 * 896):
                        break
                    higher |= plane
                if higher:
                    query = SectionQuery(query.owners | higher, fringe)
            # A regional endpoint may lie sideways inside these very
            # same signed sections, outside the incumbent opening stripe.
            # Register at most one complete ordinary level target rectangle
            # while preserving the old shoulder/higher scope and space for
            # three continuation windows. Never request a new signed key.
            finish_extra = frozenset()
            finish_column = None
            if region is not None and len(query.owners) < 4096-3*896:
                x0, z0 = (min(k[i] for k in keys)*16 for i in (0, 2))
                x1, z1 = (max(k[i] for k in keys)*16+15 for i in (0, 2))
                columns = sorted(((a,c) for a in range(x0+1,x1) for c in range(z0+1,z1)
                                  if region._contains_column((a,c))),
                                 key=lambda p: ((p[0]-goal_xz[0])**2+(p[1]-goal_xz[1])**2,
                                                (p[0]-start[0])**2+(p[1]-start[2])**2,p))
                for column in columns:
                    band = standing_box(start,(column[0],start[1],column[1])).owners
                    extra = band-query.owners
                    if (not extra or len(query.owners | band)>4096-3*896
                            or any(signed_section(pos) not in keys for pos in extra)):
                        continue
                    finish_extra, finish_column = extra, column
                    query = SectionQuery(query.owners | extra, query.opening_fringe)
                    break
            turn_owners = frozenset()
            # Vertical section crossings retain the original three-cut
            # reserve; this elbow budget applies only to horizontal groups.
            if region is not None and len({key[1] for key in keys}) == 1:
                direction = tuple(step if i == axis else 0 for i in range(3))
                band = _turn_band(far,direction,region,start[1])
                old = frozenset(p for p in band if signed_section(p)[axis] in {k[axis] for k in keys})
                new = band-old
                # Only a complete old-side elbow inside the original signed
                # request. The future band's signed projection stays adjacent.
                next_keys = {signed_section(p) for p in new}
                if (old and new and all(signed_section(p) in keys for p in old)
                        and all((*(k[:axis]),k[axis]-step,*k[axis+1:]) in keys for k in next_keys)
                        and len(query.owners|old) <= 4096-2*896):
                    turn_owners = old-query.owners
                    if turn_owners:
                        query = SectionQuery(query.owners|turn_owners,query.opening_fringe|turn_owners)
            return InitialFrontier(start, query, required, higher, finish_extra, finish_column,turn_owners)
    raise NoDryRoute("frontier_opening_scope_unavailable")


@dataclass(frozen=True, slots=True)
class LocalFinish:
    route: DryRoute
    frames: tuple[DryFrame, ...]
    dependencies: frozenset[Cell]


def finish_frontier(rows: Rows, goal_xz: tuple[int, int], start: Cell, ready, look, *,
                    terminal: DryFrame | None, forward_history: tuple[float, ...],
                    budget: DryWorkBudget, max_frames: int,
                    resume_drop: bool = False, _same_height: bool = False,
                    sand_registered: frozenset[Cell] | RegisteredHalo | None = None,
                    allow_gravel_halo: bool = False, goal_height: int | None = None,
                    shallow_valley: bool = False,
                    ordinary_height_band: tuple[int, int] | None = None,
                    allow_calibrated_crossing: bool = False,
                    allow_centered_rise: bool = False, settled_candidates: list[DryRoute] | None = None,
                    resume_double_drop: bool = False,
                    allow_soft_departure: bool = False,
                    turn_opening_rise: bool = False, direct_drop: bool = False,
                    flat_reverse_only: bool = False, allow_departure_cluster: bool = False,
                    reverse_drop_only: bool = False, reverse_rise_only: bool = False, phase_context=None) -> LocalFinish | None:
    """Try an exact caller XZ goal only inside the current proved view."""
    experiment = phase_context is not None
    if experiment and (phase_context.rows is not rows or terminal is not None or not _same_height
            or forward_history or not reverse_rise_only or not allow_centered_rise or look != (0.,0.)
            or goal_height != start[1] or ordinary_height_band != (start[1],start[1]+1)
            or resume_drop or sand_registered is not None or allow_gravel_halo or shallow_valley
            or allow_calibrated_crossing or settled_candidates is not None or resume_double_drop
            or allow_soft_departure or turn_opening_rise or direct_drop or flat_reverse_only
            or allow_departure_cluster or reverse_drop_only):
        return None
    backed_rise = (allow_centered_rise and not turn_opening_rise and not allow_gravel_halo
                   and look == (0., 0.) and goal_height == start[1] + 1
                   and centered_backing_scope(start, (goal_xz[0], goal_height, goal_xz[1]), sand_registered))
    if (not rows or goal_xz == start[::2]
            or sand_registered is not None and (not _same_height or resume_drop
                or terminal is not None and type(sand_registered) is not RegisteredHalo)):
        return None
    if reverse_rise_only and not experiment and (terminal is not None or not _same_height or forward_history
            or not allow_centered_rise or goal_height != start[1] + 1
            or goal_xz != (start[0],start[2]-1) or look != (0.,0.) or resume_drop
            or sand_registered is not None or allow_gravel_halo or shallow_valley or ordinary_height_band is not None
            or allow_calibrated_crossing or settled_candidates is not None or resume_double_drop
            or allow_soft_departure or turn_opening_rise or direct_drop or flat_reverse_only
            or allow_departure_cluster or reverse_drop_only):
        return None
    if reverse_drop_only and (terminal is not None or not _same_height or forward_history
            or goal_height != start[1] - 1 or look != (0., 0.) or resume_drop
            or sand_registered is not None or allow_gravel_halo or shallow_valley or ordinary_height_band is not None
            or allow_calibrated_crossing or allow_centered_rise or settled_candidates is not None
            or resume_double_drop or allow_soft_departure or turn_opening_rise or direct_drop
            or flat_reverse_only or allow_departure_cluster):
        return None
    if allow_departure_cluster and not flat_reverse_only:
        return None
    if flat_reverse_only and (terminal is not None or not _same_height or forward_history
            or resume_drop or sand_registered is not None or allow_gravel_halo or goal_height is not None
            or shallow_valley or ordinary_height_band is not None or allow_calibrated_crossing
            or allow_centered_rise or settled_candidates is not None or resume_double_drop
            or allow_soft_departure or turn_opening_rise or direct_drop):
        return None
    if direct_drop and (terminal is not None or resume_drop or sand_registered is not None
                        or ordinary_height_band is not None or shallow_valley or goal_height != start[1] - 2):
        return None
    if resume_double_drop and (not resume_drop or terminal is None or start[1] <= -62
            or sand_registered is not None or ordinary_height_band is not None
            or goal_height is not None or shallow_valley or allow_centered_rise):
        return None
    if allow_centered_rise and not experiment and (terminal is not None or resume_drop or sand_registered is not None and not backed_rise
            or shallow_valley or goal_height is None or goal_height <= start[1]
            or (ordinary_height_band is None and goal_height != start[1] + 1)
            or (ordinary_height_band is not None
                and ordinary_height_band != (start[1], goal_height))):
        return None
    if turn_opening_rise and (not allow_centered_rise or goal_height != start[1] + 1
                              or look != (0., 0.)):
        return None
    if terminal is not None:
        look = terminal.look
    bounds = (min(p[0] for p in rows) + 1, min(p[2] for p in rows) + 1,
              max(p[0] for p in rows) - 1, max(p[2] for p in rows) - 1)
    if not (bounds[0] <= goal_xz[0] <= bounds[2] and bounds[1] <= goal_xz[1] <= bounds[3]):
        return None
    if resume_drop and (terminal is None or start[1] <= -63):
        raise NoDryRoute("frontier_drop_unavailable")
    if ordinary_height_band is not None:
        low, high = ordinary_height_band
        if (terminal is not None or resume_drop or sand_registered is not None or shallow_valley
                or goal_height is None or not low <= goal_height <= high
                or not -63 <= low <= start[1] <= high <= 317):
            return None
        heights = (goal_height,)
    elif shallow_valley:
        if (terminal is not None or resume_drop or sand_registered is not None
                or goal_height is not None or start[1] <= -63):
            return None
        heights = (start[1],)
    elif goal_height is not None:
        if (terminal is not None or resume_drop or sand_registered is not None and not backed_rise
                or goal_height not in (start[1] - 2, start[1] - 1, start[1] + 1)):
            return None
        heights = (goal_height,)
    elif resume_drop:
        heights = (start[1] - (2 if resume_double_drop else 1),)
    elif terminal is not None or _same_height:
        heights = (start[1],)
    else:
        heights = (start[1], start[1] - 1, start[1] + 1, start[1] - 2, start[1] + 2)
    attempts = 0
    refusal = None
    for y in heights:
        if not -63 <= y <= 317 or attempts >= 3:
            continue
        target = goal_xz[0], y, goal_xz[1]
        fit = (phase_context.standing(target,target) if experiment else
               fit_standing(target, target, rows, sand_registered=sand_registered,
                            allow_gravel_halo=allow_gravel_halo))
        if fit is not TerrainFit.CLEAR:
            continue
        band = (ordinary_height_band if ordinary_height_band is not None else
                (y - 1, y) if shallow_valley else
                None if y == start[1] else (min(y, start[1]), max(y, start[1])))
        multi_rise = ordinary_height_band == (start[1], y) and y > start[1] + 1
        try:
            candidates = dry_route_candidates(rows, start, target, bounds,
                                               excluded_heading=opening_reverse(look),
                                               height_bounds=band, work_budget=budget,
                                               ordinary_nonmonotone=experiment or ordinary_height_band is not None and not multi_rise
                                               and not allow_centered_rise,
                                               ordinary_multi_rise=multi_rise,
                                               allow_centered_rise=allow_centered_rise,
                                               turn_opening_rise=turn_opening_rise, direct_drop=direct_drop,
                                               allow_calibrated_crossing=allow_calibrated_crossing and terminal is None,
                                               allow_composed_opening=allow_calibrated_crossing and terminal is None
                                               and look == (0.,0.),
                                               sand_registered=sand_registered, allow_gravel_halo=allow_gravel_halo,
                                               flat_reverse_only=flat_reverse_only,
                                               allow_departure_cluster=allow_departure_cluster,
                                               reverse_drop_only=reverse_drop_only, reverse_rise_only=reverse_rise_only,
                                               phase_context=phase_context)
            for route in islice(candidates, min(2, 3 - attempts)):
                attempts += 1
                phase_proof = None
                if experiment:
                    if tuple(b[1]-a[1] for a,b in zip(route.cells,route.cells[1:]) if a[1]!=b[1]) != (1,-1):
                        continue
                    proofs = [phase_context.prove_phase(*spec) for spec in _route_phase_specs(route)]
                    proofs.extend(phase_context.prove_phase(standing_box(c,c)) for c in (start,target))
                    if any(proof.fit is not TerrainFit.CLEAR for proof in proofs):
                        continue
                    backing = frozenset().union(*(proof.dependencies for proof in proofs))
                    if not backing <= phase_context.registered:
                        continue
                    phase_proof = PhaseRouteProof(route.cells,backing)
                    route = replace(route,sand_dependencies=backing)
                if shallow_valley and tuple(b[1] - a[1] for a, b in zip(route.cells, route.cells[1:])
                                            if a[1] != b[1]) != (-1, 1):
                    continue
                if sand_registered is not None:
                    try:
                        backing = sand_route_dependencies(route.cells, rows, registered=sand_registered,
                                                          allow_gravel_halo=allow_gravel_halo, centered_rise=backed_rise)
                    except UnprovedSand:
                        continue
                    if not backing:
                        continue
                    route = replace(route, sand_dependencies=backing)
                try:
                    frames = (compile_dry_motion(route, ready, look, max_frames=max_frames,
                                                 allow_centered_rise=allow_centered_rise,
                                                 turn_opening_rise=turn_opening_rise, direct_drop=direct_drop,
                                                 allow_flat_reverse=flat_reverse_only, reverse_drop_only=reverse_drop_only,
                                                 reverse_rise_only=reverse_rise_only, phase_proof=phase_proof)
                              if terminal is None else compile_dry_resume(
                                  route, terminal, max_frames=max_frames,
                                  forward_history=forward_history,
                                  allow_double_drop=resume_double_drop,
                                  allow_soft_departure=allow_soft_departure))
                except NoDryMotion as error:
                    refusal = refusal or error
                    if (settled_candidates is not None and not settled_candidates and multi_rise
                            and terminal is None and sand_registered is None and not allow_centered_rise
                            and str(error) == "no calibrated rise launch"):
                        settled_candidates.append(route)
                    continue
                deps = _route_owners(route) | route.sand_dependencies
                if deps <= rows.keys():
                    return LocalFinish(route, frames, deps)
        except NoDryRoute as error:
            if str(error) == "planning_budget":
                raise
    if refusal is not None:
        raise refusal
    return None


def finish_near_frontier(rows: Rows, goal: NearXZGoal, start: Cell, ready, look, *,
                         terminal: DryFrame | None, forward_history: tuple[float, ...],
                         budget: DryWorkBudget, max_frames: int,
                         sand_registered: frozenset[Cell] | RegisteredHalo | None = None,
                    allow_gravel_halo: bool = False, goal_height: int | None = None,
                    resume_drop: bool = False, shallow_valley: bool = False,
                    ordinary_height_band: tuple[int, int] | None = None,
                    allow_calibrated_crossing: bool = False,
                    allow_centered_rise: bool = False, allow_settled_rise: bool = False,
                    resume_double_drop: bool = False,
                    allow_soft_departure: bool = False,
                    turn_opening_rise: bool = False, direct_drop: bool = False,
                    flat_reverse_only: bool = False, allow_departure_cluster: bool = False,
                    reverse_drop_only: bool = False, phase_context=None) -> LocalFinish | None:
    """Propose a local finish in a typed region at the original or a declared height.

    No arrival is observed here. An already in-region start needs no movement
    proposal. A missing or incomplete view cannot be extended by this function.
    """
    if type(goal) is not NearXZGoal or not rows or len(rows) > 4096:
        return None
    if goal._contains_column(start[::2]):
        return None
    columns = sorted(
        ((x, z) for x, y, z in rows if y == start[1] - 1 and goal._contains_column((x, z))),
        key=lambda col: ((col[0] - goal.position[0])**2 + (col[1] - goal.position[1])**2,
                         (col[0] - start[0])**2 + (col[1] - start[2])**2, col),
    )
    if (flat_reverse_only or reverse_drop_only) and allow_settled_rise:
        return None
    settled = ([] if allow_settled_rise and terminal is None and not resume_drop
               and sand_registered is None and not allow_centered_rise and not shallow_valley
               and goal_height is not None and goal_height > start[1] + 1
               and ordinary_height_band == (start[1], goal_height) else None)
    refusal = None
    for column in columns:
        budget.spend()
        try:
            finish = finish_frontier(rows, column, start, ready, look, terminal=terminal,
                                     forward_history=forward_history, budget=budget,
                                     max_frames=max_frames, _same_height=True,
                                     sand_registered=sand_registered, allow_gravel_halo=allow_gravel_halo,
                                     goal_height=goal_height, resume_drop=resume_drop,
                                     shallow_valley=shallow_valley, ordinary_height_band=ordinary_height_band,
                                     allow_calibrated_crossing=allow_calibrated_crossing,
                                     allow_centered_rise=allow_centered_rise, settled_candidates=settled,
                                     resume_double_drop=resume_double_drop,
                                     allow_soft_departure=allow_soft_departure,
                                     turn_opening_rise=turn_opening_rise, direct_drop=direct_drop,
                                     flat_reverse_only=flat_reverse_only,
                                     allow_departure_cluster=allow_departure_cluster,
                                     reverse_drop_only=reverse_drop_only, reverse_rise_only=phase_context is not None,
                                     phase_context=phase_context)
        except NoDryMotion as error:
            refusal = refusal or error
            continue
        if finish is not None:
            return finish
    if settled and refusal is not None and str(refusal) == "no calibrated rise launch" and budget.remaining:
        route = settled[0]
        try:
            frames = compile_dry_motion(route, ready, look, max_frames=max_frames, allow_settled_rise=True)
        except NoDryMotion:
            pass
        else:
            deps = _route_owners(route)
            if deps <= rows.keys():
                return LocalFinish(route, frames, deps)
    if refusal is not None:
        raise refusal
    return None
