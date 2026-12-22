"""Bounded route planning over one immutable dry terrain observation."""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum, auto
from heapq import heappop, heappush
from itertools import count

from ._navigation_terrain import (
    Cell, Rows, TerrainFit, TerrainRoles, _DryDropContact, drop_phases, dry_drop_contact, _GRASS_PATH, dry_body_open, fit, fit_standing,
    _fit_wide_terminal_ground_cover, prove_dry_standing_plane, rise_envelope, section_group, signed_section, standing_box,
)

type GroundBounds = tuple[int, int, int, int]
type HorizontalGoal = tuple[int, int]

_DIRECTIONS = ((0, 1), (1, 0), (0, -1), (-1, 0))


@dataclass(frozen=True, slots=True)
class DryRoute:
    cells: tuple[Cell, ...]
    # Set to 2 only when the planner has proved that runout for every drop.
    # None keeps the original single terminal drop contract.
    proved_drop_runout: int | None = None
    feet_plane: float | None = None
    shallow_upper: Cell | None = None
    _drop_contact: tuple[Cell, _DryDropContact] | None = field(default=None, compare=False, repr=False)
    _continuation_owners: frozenset[Cell] = field(default=frozenset(), compare=False, repr=False)

    @property
    def spans(self) -> tuple[tuple[Cell, Cell], ...]:
        if len(self.cells)<2:
            return ()
        out = []
        first = self.cells[0]
        previous = first
        heading = _heading(first,self.cells[1])
        for node in self.cells[1:]:
            next_heading = _heading(previous,node)
            if next_heading != heading:
                out.append((first,previous))
                first,heading = previous,next_heading
            previous = node
        return tuple(out)+((first,previous),)


class NoDryRoute(ValueError):
    """No input was authorized; distinguish missing terrain from exclusion."""


def _heading(a: Cell, b: Cell) -> Cell:
    return b[0]-a[0],b[1]-a[1],b[2]-a[2]


def _distance(a: Cell, b: Cell) -> int:
    return abs(a[0]-b[0])+abs(a[2]-b[2])


class _Search:
    def __init__(self, rows: Rows, bounds: GroundBounds, budget: int, *, admit_top_slab=False,
                 sand_floors=None):
        self.rows = rows
        self.bounds = bounds
        self.budget = budget
        self.unknown = False
        self.admit_top_slab = admit_top_slab
        self.sand_floors = sand_floors

    def spend(self) -> None:
        if not self.budget:
            raise NoDryRoute("planning_budget")
        self.budget -= 1

    def inside(self, cell: Cell) -> bool:
        xmin,zmin,xmax,zmax = self.bounds
        x,_,z = cell
        return xmin<=x<=xmax and zmin<=z<=zmax

    def admit(self, roles: TerrainRoles, *, dry_body=None, allow_sand=True) -> bool:
        return self.clear(fit(roles,self.rows,dry_body=dry_body,
                              sand_floors=self.sand_floors if allow_sand else None))

    def stand(self, start: Cell, end: Cell) -> bool:
        return self.clear(fit_standing(start,end,self.rows,feet_y=start[1],
                                       admit_top_slab=self.admit_top_slab,sand_floors=self.sand_floors))

    def clear(self, state: TerrainFit) -> bool:
        self.unknown |= state is TerrainFit.UNKNOWN
        return state is TerrainFit.CLEAR

    def admit_drop(self, lip: Cell, landing: Cell, stop: Cell) -> bool:
        top,bottom,transit,coast=drop_phases(lip,landing,stop)
        return all((
            self.admit(top,dry_body=frozenset()),
            self.admit(bottom),
            self.admit(transit,dry_body=transit.body&bottom.body),
            self.admit(coast,dry_body=frozenset()),
        ))

    def traverse(self, start: Cell, ends: frozenset[Cell], *,
                 excluded_heading: Cell | None, vertical: bool, height_goal: int | None=None,
                 reverse_opening: bool=False, accept_frontier=None,
                 descent_floor: int | None=None, expand_frontiers=False,
                 fitted_drop_end: Cell | None=None, fitted_terminal_only: bool=False) -> Iterator[DryRoute]:
        if not ends or not self.stand(start,start):
            return
        xs,_,zs=zip(*ends,strict=True)
        x0,x1,z0,z1=min(xs),max(xs),min(zs),max(zs)

        def distance(p):
            return max(x0-p[0],p[0]-x1,0)+max(z0-p[2],p[2]-z1,0)

        serial=count()
        initial=start,None,False,False  # position, heading, fresh runway, used height
        queue=[(distance(start),0,0,0,next(serial),initial)]
        costs={initial:(0,0,0)}
        previous={}
        terminal_drops = ends if accept_frontier is None else frozenset()
        while queue:
            _,changes,turns,steps,_,state=heappop(queue)
            if costs[state]!=(steps,changes,turns):
                continue
            self.spend()
            cell,heading,runup,used_height=state
            if (cell in ends if accept_frontier is None else accept_frontier(cell)):
                path=deque()
                drop_length=0
                drops=[]
                cursor = state
                while cursor!=initial:
                    cursor,edge=previous[cursor]
                    path.extendleft(reversed(edge))
                    # Multiple drops can only use the composed two-cell macro.
                    if len(edge)>1:
                        drop_length=len(edge)
                        drops.append((cursor[0],edge[0],edge[-1]))
                path.appendleft(start)
                cells=tuple(path)
                contact, continuation = None, frozenset()
                if len(drops)==1:
                    lip,landing,stop=drops[0]
                    roles=drop_phases(lip,landing,stop)
                    geometry=dry_drop_contact(roles,self.rows)
                    if geometry is not None and descent_floor is not None and drop_length==2:
                        suffix=DryRoute(cells[cells.index(stop):]).spans
                        if len(suffix)==1:
                            watched=(*roles,standing_box(*suffix[0]))
                            if (extended:=dry_drop_contact(watched,self.rows)) is not None:
                                geometry=extended
                                continuation=frozenset().union(*(part.owners for part in watched))
                    if geometry is not None:
                        contact=lip,geometry
                yield DryRoute(cells,proved_drop_runout=2 if drop_length==2 else None,
                               _drop_contact=contact,_continuation_owners=continuation)
                if not expand_frontiers:
                    continue
            for direction,edge in self.successors(state,terminal_drops,vertical,excluded_heading,height_goal,
                                                   reverse_opening=reverse_opening,
                                                   fitted_drop_end=fitted_drop_end,
                                                   fitted_terminal_only=fitted_terminal_only):
                if descent_floor is not None and not descent_floor<=edge[-1][1]<=cell[1]:
                    continue
                y_changed=edge[-1][1]!=cell[1]
                following=edge[-1],direction,not y_changed,used_height or y_changed
                next_cost=(steps+len(edge),changes+int(y_changed),
                           turns+int(heading is not None and heading!=direction))
                if following in costs and costs[following]<=next_cost:
                    continue
                costs[following]=next_cost
                previous[following]=state,edge
                n,h,t=next_cost
                heappush(queue,(n+distance(edge[-1]),h,t,n,next(serial),following))

    def successors(self, state, ends, vertical, excluded_heading, height_goal=None, *,
                   reverse_opening=False, fitted_drop_end: Cell | None=None,
                   fitted_terminal_only: bool=False):
        cell,heading,runup,used_height=state
        x,y,z=cell
        for dx,dz in _DIRECTIONS:
            direction=dx,0,dz
            first_reverse = heading is None and direction==excluded_heading
            if (heading is None and first_reverse!=reverse_opening
                    or used_height and heading==(-dx,0,-dz)):
                continue
            level=x+dx,y,z+dz
            if not self.inside(level):
                continue
            if self.stand(cell,level):
                yield direction,(level,)
                # The foot cell is empty and the cell below is solid. A rise
                # needs the first as support; a drop needs the second clear.
                continue
            if not vertical or first_reverse:
                # The reversal is only proved on a level, dry first edge.
                continue
            if (not fitted_terminal_only and y<317 and (height_goal is None or y<height_goal)
                    and runup and heading==direction):
                upper=x+dx,y+1,z+dz
                if self.admit(rise_envelope(cell,upper),dry_body=frozenset((cell,upper)),allow_sand=False):
                    yield direction,(upper,)
            if (y<=-63 or used_height and not runup
                    or height_goal is not None and (y<=height_goal or not runup or heading!=direction)):
                continue
            landing=x+dx,y-1,z+dz
            runout=x+2*dx,y-1,z+2*dz
            stop=x+3*dx,y-1,z+3*dz
            # Three-cell coasting is the legacy one-drop terminal program.
            # Only select it atomically, with no other height transition.
            if not used_height and stop in ends and (
                    (not fitted_terminal_only and self.admit_drop(cell,landing,stop)) or (
                        stop==fitted_drop_end and not self.admit_top_slab
                        and self.sand_floors is None
                        and _fit_wide_terminal_ground_cover(cell,landing,stop,self.rows))):
                yield direction,(landing,runout,stop)
            if not fitted_terminal_only and self.inside(runout) and self.admit_drop(cell,landing,runout):
                yield direction,(landing,runout)


def _signed_frontier_routes(rows, start, target, bounds, cold_keys, *, excluded_heading,
                            max_work=2048, descent_floor=None):
    """Find reachable model stops beside one exact unread signed face."""
    for route,_ in _signed_frontier_choices(
            rows,start,target,bounds,(cold_keys,),excluded_heading=excluded_heading,
            max_work=max_work,descent_floor=descent_floor):
        yield route


def _signed_frontier_choices(rows, start, target, bounds, cold_faces, *, excluded_heading,
                             max_work=2048, descent_floor=None, expand_frontiers=False,
                             exterior_detours=frozenset()):
    """Search watched geometry once; never combine unknown roles across faces."""
    target_cell = target[0],start[1],target[1]
    origin_distance = _distance(start,target_cell)
    if (type(max_work) is not int or not 1<=max_work<=2048 or not cold_faces
            or any(type(keys) is not frozenset or not keys
                   or any(type(key) is not tuple or len(key)!=3 or any(type(axis) is not int for axis in key)
                          for key in keys)
                   or section_group(frozenset(tuple(axis<<4 for axis in key) for key in keys)) is None
                   for keys in cold_faces)):
        raise ValueError("invalid signed frontier scope")
    cold_union = frozenset.union(*cold_faces)
    if any(signed_section(pos) in cold_union for pos in rows):
        raise ValueError("invalid signed frontier scope")
    search = _Search(rows,bounds,max_work)
    if not search.inside(start):
        raise NoDryRoute("outside_terrain_window")
    exterior_union = frozenset().union(*(cold_faces[i] for i in exterior_detours))
    matched = ()

    def accept(cell):
        nonlocal matched
        distance = _distance(cell,target_cell)
        if distance >= origin_distance:
            return False
        x,y,z = cell
        choices = set()
        # An exit is a hypothesis for requesting one face, never an available edge.
        for dx,dz in _DIRECTIONS:
            next_cell = x+dx,y,z+dz
            next_distance = _distance(next_cell,target_cell)
            if next_distance>=origin_distance or next_distance>=distance and not exterior_detours:
                continue
            roles = standing_box(cell,next_cell)
            if next_distance>distance and not any(
                    signed_section(pos) in exterior_union for pos in roles.owners-roles.body-roles.support):
                continue
            missing = frozenset(pos for pos in roles.owners if rows.get(pos) is None)
            if not missing:
                continue
            needed = frozenset(map(signed_section,missing))
            fitting = tuple(i for i,keys in enumerate(cold_faces) if needed<=keys and
                            (next_distance<distance if i not in exterior_detours else
                             next_distance>distance and not missing&(roles.body|roles.support)))
            if not fitting:
                continue
            present = roles.owners-missing
            known = TerrainRoles(present,roles.support&present,roles.body&present)
            if fit(known,rows) is TerrainFit.CLEAR and search.stand(cell,cell):
                choices.update(fitting)
                if len(choices)==len(cold_faces):
                    break
        matched = tuple(sorted(choices))
        return bool(matched)

    for route in search.traverse(start,frozenset((target_cell,)),excluded_heading=excluded_heading,
                                 vertical=True,accept_frontier=accept,descent_floor=descent_floor,
                                 expand_frontiers=expand_frontiers):
        yield route,matched


def _rolling_goal_routes(rows, start, target, bounds, *, excluded_heading, _search=None):
    """Find stances at the user's XZ compatible with the resumed motion model."""
    search = _Search(rows,bounds,2048) if _search is None else _search
    x,z = target
    y = start[1]
    ends = frozenset(cell for cell in ((x,y,z),(x,y-1,z)) if cell[1]>=-63
                     and search.inside(cell) and search.stand(cell,cell))
    if search.inside(start):
        yield from search.traverse(start,ends,excluded_heading=excluded_heading,
                                   vertical=True,descent_floor=y-1)


def _one_xz_targets(rows, start, goal, goal_y, *, flat_only):
    x,z=goal
    _,y,_=start
    if not flat_only and goal_y in (y-2,y+2) and -63<=goal_y<=317:
        return frozenset(((x,goal_y,z),))
    wanted=set()
    if goal_y in (None,y):
        wanted.add((x,y,z))
    if not flat_only:
        below=(x,y-1,z)
        if y>-63 and goal_y in (None,y-1) and dry_body_open(rows.get(below)):
            wanted.add(below)
        if y<317 and goal_y in (None,y+1):
            wanted.add((x,y+1,z))
    return frozenset(wanted)


class PointSupport(Enum):
    ORDINARY = auto()
    SAME_PLANE_TOP_SLAB = auto()


def point_support(rows: Rows, start: Cell, goal: HorizontalGoal, goal_y: int | None) -> PointSupport:
    # Preserve the published point modes: XZ may select another height
    # when its start is already proved; Foot can request this plane exactly.
    if goal_y not in (None,start[1]):
        return PointSupport.ORDINARY
    cells=start,(goal[0],start[1],goal[1])
    fits=tuple(fit_standing(c,c,rows,feet_y=start[1]) for c in cells)
    if (goal_y is None and fits[0] is not TerrainFit.UNKNOWN) or TerrainFit.UNKNOWN not in fits:
        return PointSupport.ORDINARY
    if all(state is TerrainFit.CLEAR or state is TerrainFit.UNKNOWN and
            fit_standing(c,c,rows,feet_y=start[1],admit_top_slab=True) is TerrainFit.CLEAR
           for c,state in zip(cells,fits,strict=True)):
        return PointSupport.SAME_PLANE_TOP_SLAB
    return PointSupport.ORDINARY


def _shallow_straight(rows, start, target, reverse, max_work):
    if reverse is None or reverse[1]!=0 or abs(reverse[0])+abs(reverse[2])!=1:
        return None
    x,y,z=start
    dx,dz=target[0]-x,target[1]-z
    length=abs(dx)+abs(dz)
    sx,sz=-reverse[0],-reverse[2]
    if not 1<=length<=max_work or (dx,dz)!=(sx*length,sz*length):
        return None
    # One forward strip with at most one supported +1/16 transition.
    plane=y-1/16
    cells=tuple((x+sx*i,y,z+sz*i) for i in range(length+1))
    upper = None
    for i,(a,b,c) in enumerate(cells):
        support=prove_dry_standing_plane((a,b-1,c),rows,allow_upper_torch=bool(i))
        if support is None:
            return None
        if i and support[0]==y:
            if upper is None:
                upper=cells[i]
        elif upper is not None or support[0]!=plane:
            return None
    if upper is not None and upper==cells[-1]:
        return None  # Keep one clear upper continuation column after contact.
    return DryRoute(cells,feet_plane=plane,shallow_upper=upper)


def _dry_route_candidates(rows: Rows, start: Cell, goal: HorizontalGoal, bounds: GroundBounds, *,
                   max_work: int=2048, excluded_heading: Cell | None=None,
                   goal_y: int | None=None, flat_only: bool=False, sand_floors=None,
                   detour: tuple[Rows, GroundBounds] | None=None,
                   allow_flat_reverse: bool=False, projected=None,
                   support: PointSupport=PointSupport.ORDINARY, allow_shallow: bool=False,
                   fitted_drop_end: Cell | None=None) -> Iterator[DryRoute]:
    """Bounded traversal over full dry stances, with exact endpoint semantics."""
    slab_plane=support is PointSupport.SAME_PLANE_TOP_SLAB
    if slab_plane:
        flat_only=True
        allow_flat_reverse=False
        detour=projected=sand_floors=None
    if type(max_work) is not int or not 1<=max_work<=2048:
        raise ValueError("invalid dry route work limit")
    try:
        candidates=_one_xz_targets(rows,start,goal,goal_y,flat_only=flat_only)
    except ValueError as error:
        raise NoDryRoute("stock_navigation_geometry_unavailable") from error
    search=_Search(rows,bounds,max_work,admit_top_slab=slab_plane,sand_floors=sand_floors)
    lower=(goal[0],start[1]-1,goal[1])
    if flat_only or goal_y not in (None,lower[1]) or fitted_drop_end!=lower:
        fitted_drop_end=None
    if not search.inside(start) or not search.inside((goal[0],start[1],goal[1])):
        raise NoDryRoute("outside_terrain_window")
    if allow_shallow and not slab_plane and goal_y is None and not flat_only:
        shallow=_shallow_straight(rows,start,goal,excluded_heading,max_work)
        if shallow is not None:
            yield shallow
            return
    ends=frozenset(p for p in candidates if search.stand(p,p))
    # Do not compete with an already proved ordinary column endpoint. If
    # one has a proof, the existing XZ search and route order are unchanged.
    if goal_y is None and ends:
        fitted_drop_end=None
    fitted_terminal_only=False
    if (not ends and fitted_drop_end is not None and lower not in candidates
            and -63 <= lower[1] <= 317 and search.stand(lower,lower)):
        # A newly eligible endpoint is only reachable by the exact three-cell
        # terminal edge, never by a different height change and a flat tail.
        ends=frozenset((lower,))
        fitted_terminal_only=True
    if not ends:
        # A lower foot cell outside the proved dry ground-cover set is not
        # eligible. Its already watched stance may still prove it blocked.
        if not flat_only and start[1]>-63 and goal_y in (None,lower[1]) and lower not in candidates:
            lower_fit=fit(standing_box(lower,lower),rows,sand_floors=sand_floors)
            if lower_fit is TerrainFit.UNKNOWN:
                search.unknown=True
            elif lower_fit is TerrainFit.BLOCKED:
                candidates=candidates|{lower}
            else:
                # A geometrically clear but unsupported action is not a blocker.
                raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")
        if candidates and not search.unknown:
            raise NoDryRoute("goal_stance_blocked_in_window")
        raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")
    height_goal=goal_y if not flat_only and goal_y in (start[1]-2,start[1]+2) else None
    found=False
    for route in search.traverse(start,ends,excluded_heading=excluded_heading,
                                 vertical=not flat_only,height_goal=height_goal,
                                 fitted_drop_end=fitted_drop_end,
                                 fitted_terminal_only=fitted_terminal_only):
        found=True
        yield route
    if not found and not fitted_terminal_only and detour is not None and search.budget:
        # A proved straight-lane route keeps priority. Only a remaining
        # fraction of the original frontier budget is available to detour.
        alternate_rows,alternate_bounds = detour
        alternate = _Search(alternate_rows,alternate_bounds,search.budget)
        for route in alternate.traverse(start,ends,excluded_heading=excluded_heading,vertical=False):
            found=True
            yield route
        search.unknown |= alternate.unknown
        search.budget = alternate.budget
    if not found and allow_flat_reverse and excluded_heading is not None and search.budget:
        # Prefer every existing nonreverse opening, including the signed
        # detour. A reverse start may spend only the remaining work.
        for route in search.traverse(start,ends,excluded_heading=excluded_heading,vertical=not flat_only,
                                     height_goal=height_goal,reverse_opening=True,
                                     fitted_drop_end=fitted_drop_end,
                                     fitted_terminal_only=fitted_terminal_only):
            found=True
            yield route
    if not found and not fitted_terminal_only and projected is not None and search.budget:
        # Revisit only within the original signed sections, sharing the
        # narrow pass's work limit and already proved target stances.
        search.rows,search.bounds=projected
        for route in search.traverse(start,ends,excluded_heading=excluded_heading,vertical=not flat_only,
                                     height_goal=height_goal):
            found=True
            yield route
    if not found:
        raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")


def plan_dry_route(rows: Rows, start: Cell, goal: HorizontalGoal, bounds: GroundBounds, *,
                   max_work: int=2048, excluded_heading: Cell | None=None,
                   goal_y: int | None=None, flat_only: bool=False) -> DryRoute:
    return next(_dry_route_candidates(rows,start,goal,bounds,max_work=max_work,
                                      excluded_heading=excluded_heading,goal_y=goal_y,flat_only=flat_only))


def _dry_region_candidates(rows: Rows, start: Cell, targets: frozenset[Cell], bounds: GroundBounds, *,
                    excluded_heading: Cell | None=None, adjacent_levels: bool=False,
                    allow_flat_reverse: bool=False, projected=None) -> Iterator[DryRoute]:
    """Share the bounded work across the original region and signed flat projection."""
    search=_Search(rows,bounds,2048,admit_top_slab=not adjacent_levels)
    if adjacent_levels:
        candidates={cell for x,_,z in targets for cell in _one_xz_targets(rows,start,(x,z),None,flat_only=False)
                    if cell[1]!=start[1]}
        targets=frozenset(cell for cell in candidates if search.admit(standing_box(cell,cell)))
    found=False
    for route in search.traverse(start,targets,excluded_heading=excluded_heading,vertical=adjacent_levels):
        found=True
        yield route
    if not found and not adjacent_levels and allow_flat_reverse and excluded_heading is not None and search.budget:
        for route in search.traverse(start,targets,excluded_heading=excluded_heading,
                                     vertical=False,reverse_opening=True):
            found=True
            yield route
    if not found and not adjacent_levels and projected is not None and search.budget:
        search.rows,search.bounds=projected
        search.admit_top_slab=False
        for route in search.traverse(start,targets,excluded_heading=excluded_heading,vertical=False):
            found=True
            yield route
    if not found:
        raise NoDryRoute("geometry_unproven" if search.unknown else "ordinary_plan_unavailable")


def plan_dry_region(rows: Rows, start: Cell, targets: frozenset[Cell], bounds: GroundBounds, *,
                    excluded_heading: Cell | None=None, adjacent_levels: bool=False,
                    allow_flat_reverse: bool=False) -> DryRoute:
    return next(_dry_region_candidates(rows,start,targets,bounds,excluded_heading=excluded_heading,
                                      adjacent_levels=adjacent_levels,allow_flat_reverse=allow_flat_reverse))


@dataclass(frozen=True, slots=True)
class _ContinuousDescent:
    """Geometry nomination only: no proof of movement, rest, or arrival."""

    prefix: DryRoute
    contacts: tuple[Cell, ...]  # starts at the lip
    stop: Cell                 # grounded progress, not an arrival result
    requested_xz: HorizontalGoal
    roles: tuple[TerrainRoles, ...]

    @property
    def owners(self) -> frozenset[Cell]:
        return frozenset().union(*(role.owners for role in self.roles))


def _nominate_continuous_descent(search: _Search, start: Cell, target: HorizontalGoal, *,
                                reverse: Cell, expired) -> _ContinuousDescent | None:
    """Nominate once with the rolling planner's existing remaining work."""
    end = target[0],start[1],target[1]
    if not search.inside(start):
        return None
    choices = None
    origin_distance = _distance(start,end)

    def ahead(cell, dx, dz):
        return cell[0]+dx,cell[1],cell[2]+dz

    def accept(lip):
        nonlocal choices
        if expired():
            raise TimeoutError
        if lip==start:
            return False
        for dx,dz in _DIRECTIONS:
            contacts,roles = [lip],[]
            upper = lip
            while _distance(upper,end) and upper[1]>-63:
                if expired():
                    raise TimeoutError
                search.spend()
                level = ahead(upper,dx,dz)
                if not search.inside(level) or _distance(level,end)>=_distance(upper,end):
                    break
                if search.stand(upper,level):
                    if len(contacts)>2 and _distance(level,end)<origin_distance:
                        choices = tuple(contacts),level,(*roles,standing_box(upper,level))
                        return True
                    break
                lower = level[0],level[1]-1,level[2]
                top,bottom = standing_box(upper,upper),standing_box(lower,lower)
                across = standing_box(upper,level)
                transit = TerrainRoles(across.owners|bottom.owners,frozenset(),
                                       across.body|bottom.body|{level})
                if (not search.admit(top,dry_body=frozenset(),allow_sand=False)
                        or not search.admit(bottom,dry_body=frozenset(),allow_sand=False)
                        or not search.admit(transit,dry_body=frozenset(),allow_sand=False)):
                    break
                contacts.append(lower)
                roles.extend((top,bottom,transit))
                upper = lower
        return False

    route = next(search.traverse(start,frozenset((end,)),excluded_heading=reverse,
                                 vertical=False,accept_frontier=accept),None)
    if route is None:
        return None
    contacts,stop,roles = choices
    return _ContinuousDescent(route,contacts,stop,target,
                              (*(standing_box(a,b) for a,b in zip(route.cells,route.cells[1:])),*roles))
