"""Pure signed window geometry for rolling navigation."""

from itertools import product

from ._navigation_motion import NoDryMotion
from ._navigation_plan import NoDryRoute, _distance, _signed_frontier_choices
from ._navigation_sections import SectionQuery
from ._navigation_terrain import (
    TerrainFit, TerrainRoles, _dry_primary, _dry_states, drop_phases, fit, rise_envelope,
    signed_section, standing_box,
)


def _stance_keys(cell):
    x,y,z=cell
    return frozenset(product(range((x-1)>>4,((x+1)>>4)+1),
                             range((y-1)>>4,((y+2)>>4)+1),
                             range((z-1)>>4,((z+1)>>4)+1)))


def _rolling_goalward_faces(start, goal, keys):
    """Find adjacent unfinished signed faces, without proposing a move.

    None means the target's stance keys are already present. An empty tuple
    means its missing scope is not a compact, adjacent rolling read.
    """
    target=goal.position[0],start[1],goal.position[1]
    target_keys=tuple(_stance_keys((target[0],y,target[2]))
                      for y in (start[1],start[1]-1) if y>=-63)
    if any(required<=keys for required in target_keys):
        return None
    options={}

    def offer(anchor, axis, group, step, *, fallback=False, adjacent=None):
        try:
            _,query=_rolling_followup(anchor,goal,axis,group,step,keys,preserve_lane=True)
        except ValueError:
            return
        if adjacent is not None and adjacent not in query.keys:
            return
        key = axis,step,group,query.keys
        priority = fallback,abs(anchor[0]-target[0])+abs(anchor[2]-target[2])
        if key not in options or priority<options[key][0]:
            options[key] = priority,(axis,step,group,query)

    axes=sorted((0,2),key=lambda i:abs(target[i]-start[i]),reverse=True)
    for axis in axes:
        delta=target[axis]-start[axis]
        if not delta:
            continue
        step=1 if delta>0 else -1
        stop=start
        for coord in range(start[axis]+step,target[axis]+step,step):
            cell=(*start[:axis],coord,*start[axis+1:])
            missing=_stance_keys(cell)-keys
            if not missing:
                stop=cell
                continue
            groups={key[axis] for key in missing}
            if len(groups)==1:
                offer(stop,axis,next(iter(groups)),step)
            break

    def offer_adjacent(key, axis, step, *, fallback=False):
        # The anchor is a query-shape witness, not a waypoint or pose.
        across = 2-axis
        anchor = list(start)
        anchor[axis] = key[axis]*16+(-2 if step>0 else 17)
        anchor[across] = min(key[across]*16+14,max(key[across]*16+1,target[across]))
        anchor = tuple(anchor)
        if _stance_keys(anchor)<=keys:
            offer(anchor,axis,key[axis],step,fallback=fallback,adjacent=key if fallback else None)

    # Both center lines can already be covered while the target's corner
    # is not. Offer only a target-required section across a watched face;
    # the anchor is a query-shape witness, not a waypoint or pose.
    missing_goal = frozenset.union(*target_keys)-keys
    for key in sorted(missing_goal):
        for axis in axes:
            delta=target[axis]-start[axis]
            if not delta:
                continue
            step=1 if delta>0 else -1
            neighbor=list(key)
            neighbor[axis]-=step
            if tuple(neighbor) not in keys:
                continue
            offer_adjacent(key,axis,step)

    # A gap beside a watched flank can be the next step toward the target,
    # even if neither center line intersects it. Keep existing options first;
    # the selector still requires one published face, a reachable watched
    # stop with net progress, and a valid exact recentered follow-up.
    for axis in axes:
        delta = target[axis]-start[axis]
        if not delta:
            continue
        step = 1 if delta>0 else -1
        limit = (max if step>0 else min)(key[axis] for key in missing_goal)
        for known in sorted(keys):
            if (limit-known[axis])*step<=0:
                continue
            key = (*known[:axis],known[axis]+step,*known[axis+1:])
            if key not in keys:
                offer_adjacent(key,axis,step,fallback=True)
    return tuple(face for _,face in sorted(options.values(),key=lambda item:item[0]))


def _rolling_side_query(stop, axis, step, key):
    out = (*stop[:axis],stop[axis]+step,*stop[axis+1:])
    owners = frozenset(pos for pos in standing_box(stop,out).owners if signed_section(pos)==key)
    return out,SectionQuery(owners,center_at_key=True)


def _rolling_side_faces(start, goal, keys):
    """Offer an adjacent flank read only where its exit could still gain ground."""
    target = goal.position[0],start[1],goal.position[1]
    distance = _distance(start,target)
    options = {}
    for known in sorted(keys):
        if known[1] not in (start[1]>>4,(start[1]-1)>>4):
            continue
        for axis in (0,2):
            across = 2-axis
            for step in (-1,1):
                group = known[axis]+step
                key = (*known[:axis],group,*known[axis+1:])
                if key in keys:
                    continue
                anchor = list(start)
                anchor[axis] = group*16+(-2 if step>0 else 17)
                anchor[across] = min(known[across]*16+14,max(known[across]*16+1,target[across]))
                try:
                    out,query = _rolling_side_query(tuple(anchor),axis,step,key)
                except ValueError:
                    continue
                after = _distance(out,target)
                if _distance(tuple(anchor),target)<after<distance:
                    options[axis,step,key] = (after,(axis,step,group,query))
    return tuple(face for _,face in sorted(options.values(),key=lambda item:item[0]))


def _rolling_lower_goal_scope(rows, start, goal, watched_keys):
    """One missing section below an entirely dry, known-air goal neighborhood."""
    x,z = goal.position
    y = (start[1]>>4)<<4
    upper = frozenset(product(range(x-1,x+2),range(y,y+16),range(z-1,z+2)))
    keys = frozenset(map(signed_section,upper))
    if len(keys)!=1 or not keys<=watched_keys or y<=-64:
        return None
    lower = frozenset((a,b-16,c) for a,b,c in upper)
    if any(signed_section(pos) in watched_keys for pos in lower):
        return None
    states = _dry_states()
    if any(_dry_primary(rows.get(pos),states)!=states.air for pos in upper):
        return None
    return SectionQuery(lower,center_at_key=True),upper


def _rolling_windows(start, goal):
    """Yield one compact signed cut at a time along one level axis."""
    target = goal.position[0],start[1],goal.position[1]
    axis = max((0,2),key=lambda i:abs(target[i]-start[i]))
    step = 1 if target[axis]>start[axis] else -1
    group = start[axis] >> 4
    # The first read spans at most two adjacent columns along the lane,
    # including the original stance's halo. Each later read adds one.
    if (start[axis]-step)>>4 == group:
        group += step
    cursor,initial = start,True
    while cursor[axis]!=target[axis]:
        stop = group*16 + (14 if step>0 else 1)  # Keep the complete stop halo inside the read.
        coord = min(stop,target[axis]) if step>0 else max(stop,target[axis])
        end = (*start[:axis],coord,*start[axis+1:])
        if (coord-cursor[axis])*step<=0:
            raise NoDryRoute("frontier_scope_unavailable")
        rows = standing_box(cursor,end).owners
        if not initial:
            rows = frozenset(pos for pos in rows if signed_section(pos)[axis]==group)
        yield end,SectionQuery(rows)
        cursor,initial,group = end,False,group+step


def _rolling_followup(stop, goal, axis, group, step, watched_keys, *, preserve_lane=False):
    target = goal.position[0],stop[1],goal.position[1]
    stop_edge = group*16+(14 if step>0 else 1)
    coord = min(stop_edge,target[axis]) if step>0 else max(stop_edge,target[axis])
    if (coord-stop[axis])*step<=0:
        raise NoDryRoute("frontier_scope_unavailable")
    end = target if coord==target[axis] and not preserve_lane else (*stop[:axis],coord,*stop[axis+1:])
    owners = frozenset(pos for pos in standing_box(stop,end).owners
                       if signed_section(pos)[axis]==group and signed_section(pos) not in watched_keys)
    return end,SectionQuery(owners)


def _rolling_route_owners(route):
    owners = set()
    for n,(a,b) in enumerate(zip(route.cells,route.cells[1:])):
        if a[1]==b[1]:
            owners.update(standing_box(a,b).owners)
        elif a[1]<b[1]:
            owners.update(rise_envelope(a,b).owners)
        else:
            end = n+2 if route.proved_drop_runout==2 else len(route.cells)-1
            for roles in drop_phases(a,b,route.cells[end]):
                owners.update(roles.owners)
    return frozenset(owners)


def _rolling_frontier_exit(rows, end, axis, step, query, *, exterior_only=False):
    out = list(end)
    out[axis] += step
    roles = standing_box(end,tuple(out))
    missing = frozenset(pos for pos in roles.owners if rows.get(pos) is None)
    if (not missing or not missing<=query.owners
            or exterior_only and missing&(roles.body|roles.support)):
        return False
    present = roles.owners-missing
    return fit(TerrainRoles(present,roles.support&present,roles.body&present),rows) is TerrainFit.CLEAR



def _select_rolling_face(rows, start, goal, bounds, watched_keys, faces, *, reverse,
                         descent_floor, can_request, compile_leg, expired, side_faces=(),
                         side_admissible=None):
    """Choose one published followup before writing any movement for this window."""
    side = frozenset(range(len(faces),len(faces)+len(side_faces)))
    faces += side_faces
    target = goal.position[0],start[1],goal.position[1]
    candidates = _signed_frontier_choices(
        rows,start,goal.position,bounds,tuple(frozenset(face[3].keys) for face in faces),
        excluded_heading=reverse,descent_floor=descent_floor,expand_frontiers=True,
        exterior_detours=side,
    )
    best = None
    best_rank = len(faces)
    failure = "geometry_unproven"
    try:
        for route,ranks in candidates:
            if expired():
                raise TimeoutError
            dest = route.cells[-1]
            for rank in ranks:
                if rank>=best_rank:
                    break
                axis,step,group,preview = faces[rank]
                exterior = rank in side
                try:
                    if exterior:
                        (key,) = preview.keys
                        followup = _rolling_side_query(dest,axis,step,key)
                        if (key in watched_keys or not
                                _distance(dest,target)<_distance(followup[0],target)<_distance(start,target)):
                            continue
                    else:
                        followup = _rolling_followup(dest,goal,axis,group,step,watched_keys,preserve_lane=True)
                except ValueError:
                    continue
                query = followup[1]
                if (not can_request(query) or not _rolling_frontier_exit(
                        rows,dest,axis,step,query,exterior_only=exterior)):
                    continue
                try:
                    frames = compile_leg(route)
                except NoDryMotion as error:
                    failure = str(error)
                    continue
                tail = frames[-1]
                x,eye,z = tail.position
                if (tail.effort or tail.jump_edge or any(tail.delta)
                        or (int(x//1),round(eye-1.62),int(z//1))!=dest):
                    failure = "terminal_pose_unavailable"
                    continue
                selected = None
                if exterior:
                    selected = (_rolling_route_owners(route)|
                                (standing_box(dest,followup[0]).owners-query.owners))
                    if side_admissible is not None and not side_admissible(selected,query):
                        continue
                best_rank,best = rank,(route,frames,followup,selected)
                if not rank:
                    return best
                break
    except NoDryRoute as error:
        if best is None or str(error)!="planning_budget":
            raise
    if expired():
        raise TimeoutError
    if best is not None:
        return best
    raise NoDryRoute(failure)
