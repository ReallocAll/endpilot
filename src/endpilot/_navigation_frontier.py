"""Pure proposed dynamic signed frontier. No reading or writing authority."""
from dataclasses import dataclass
from itertools import islice
from typing import Callable

from ._navigation_motion import DryFrame, NoDryMotion, compile_dry_motion, compile_dry_resume, opening_reverse
from ._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute, dry_route_candidates
from ._navigation_sections import SectionQuery
from ._navigation_terrain import Cell, Rows, TerrainFit, TerrainRoles, fit_roles, fit_standing, signed_section, standing_box, rise_envelope, drop_phases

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
                       for pos in owners for coord in range(stance[across]-3,stance[across]+4)
                       if signed_section((*pos[:across],coord,*pos[across+1:])) in keys)
    expanded=owners|expanded
    expanded |= frozenset((x,yy,z) for x,y,z in expanded
                          for yy in range(max(-64,stance[1]-3),min(319,stance[1]+4)+1)
                          if signed_section((x,yy,z)) in keys)
    if len(registered|expanded)<=4096:
        query=SectionQuery(expanded)
    return query, frozenset(present)

def propose_frontier(rows: Rows, reads: tuple[SectionQuery,...], allows: Callable[[SectionQuery],bool],
                     goal_xz: tuple[int,int], start: Cell, ready, look, *,
                     visited: frozenset[Cell], budget: DryWorkBudget, remaining_frames: int,
                     remaining_ns: int, terminal: DryFrame|None=None, forward_history: tuple[float,...]=(),
                     stage_cap: int=5) -> FrontierProposal:
    """Bounded selection of a reachable neutral cut; never complete a global goal."""
    if (not reads or type(stage_cap) is not int or not 1<=stage_cap<=5 or len(reads)>=stage_cap
            or type(remaining_frames) is not int or not 1<remaining_frames
            or type(remaining_ns) is not int or remaining_ns<=0):
        raise NoDryRoute("frontier_budget")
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
    def distance(c): return abs(c[0]-goal_xz[0])+abs(c[2]-goal_xz[1])
    initial_distance=distance(start)
    if not initial_distance:
        raise NoDryRoute("local_goal_not_frontier")
    ys=range(max(-63,start[1]-2),min(317,start[1]+2)+1) if terminal is None else (start[1],)
    # Candidate enumeration is bounded by the existing 4096 registered
    # owners; search work and compiler attempts are separately bounded.
    points=sorted((p for p in rows if p[1] in ys and 0<distance(p)<initial_distance and p not in visited),
                  key=lambda p:(distance(p),abs(p[1]-start[1]),p))
    bounds=(min(p[0] for p in rows)+1,min(p[2] for p in rows)+1,
            max(p[0] for p in rows)-1,max(p[2] for p in rows)-1)
    attempts=searches=0
    for stance in points:
        # A candidate standing proof can be checked before consuming A*
        # work. Charge each point examined to the shared budget as well.
        budget.spend()
        if fit_standing(stance,stance,rows) is not TerrainFit.CLEAR:
            continue
        options=[]
        for dx,dz in ((0,1),(1,0),(0,-1),(-1,0)):
            d=(dx,0,dz)
            if distance((stance[0]+dx,stance[1],stance[2]+dz))>=distance(stance):
                continue
            if q:=_next_query(stance,d,rows,oldkeys,registered,allows):
                options.append((d,*q))
        if not options:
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
                except NoDryMotion: continue
                if not frames or frames[-1].effort or frames[-1].jump_edge or frames[-1].delta!=(0.,0.,0.):
                    continue
                deps=_route_owners(route)
                if not deps<=rows.keys():
                    continue
                d,q,known=options[0]
                return FrontierProposal(route,frames,deps|known,q,d)
        except NoDryRoute as error:
            if str(error)=="planning_budget": raise
    raise NoDryRoute("frontier_geometry_unproven")
