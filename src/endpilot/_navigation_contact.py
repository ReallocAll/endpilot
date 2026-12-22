"""Continue one signed dry corridor from an exact grounded compiler cursor."""

from dataclasses import dataclass
from itertools import product
from math import ceil, floor, hypot

from ._navigation_motion import (
    _BODY_HALF_WIDTH, _GOAL_RADIUS, _LANE_HALF_WIDTH, _LANE_MARGIN, _RESUME_HORIZONTAL_ERROR,
    DryFrame, _GroundTail, _State,
    _SOFT_EFFORTS, _YAW, NoDryMotion, _approach_turn, _effort, _fall_velocity, _frame,
    _forward_reentry_spans, _ground_step, _inside, _lane, _passive_air_step, _wire_center, forward_tail,
)
from ._navigation_terrain import dry_drop_contact


@dataclass(frozen=True, slots=True)
class _Contact:
    horizontal: _State
    feet: float
    vertical: float
    supported: bool
    shortened: bool


def _horizontal_envelope(center):
    """Enclose every inherited offset and its monotone F32 wire image."""
    lo = tuple(axis-_RESUME_HORIZONTAL_ERROR for axis in center)
    hi = tuple(axis+_RESUME_HORIZONTAL_ERROR for axis in center)
    return tuple((min(a,pa),max(b,pb)) for a,b,pa,pb in zip(lo,hi,_wire_center(lo),_wire_center(hi),strict=True))


def _owner_ranges(extent):
    lo,hi = extent
    h = _BODY_HALF_WIDTH
    if hi-lo>=h:
        raise NoDryMotion("packed uncertainty is too wide for signed contact")
    # Include every possible owner range, not only the corner samples:
    # the low (floor) and high (ceil) boundaries can change independently.
    return tuple(range(first,last)
                 for first in range(floor(lo-h),floor(hi-h)+1)
                 for last in range(ceil(lo+h),ceil(hi+h)+1))


def _clip(world, center, feet, dy):
    value = world.clip_y(center,feet,dy)
    xx,zz = map(_owner_ranges,_horizontal_envelope(center))
    if (value is None or any(not x or not z or world._clip_y_owners(x,z,feet,dy)!=value
                             for x,z in product(xx,zz))):
        raise NoDryMotion("signed vertical contact is not uniform across the resume envelope")
    return value


def _support(world, center, feet):
    return _clip(world,center,feet,_fall_velocity(0.))==(feet,True)


def _clear_body(world, a, b, feet):
    aa,bb = _horizontal_envelope(a),_horizontal_envelope(b)
    pa,pb = _wire_center(a),_wire_center(b)
    # Keep the original nominal clearance; also cover every possible
    # physically swept body from the inherited horizontal envelope.
    margin = _LANE_HALF_WIDTH+_LANE_MARGIN
    body = _BODY_HALF_WIDTH+_LANE_MARGIN

    def swept(axis):
        low=min(min(a[axis],b[axis],pa[axis],pb[axis])-margin,aa[axis][0]-body,bb[axis][0]-body)
        high=max(max(a[axis],b[axis],pa[axis],pb[axis])+margin,aa[axis][1]+body,bb[axis][1]+body)
        return range(floor(low),ceil(high))

    return all(pos in world.known and pos not in world.cubes
               for pos in product(swept(0),range(floor(feet),ceil(feet+1.8)),swept(1)))


def _signed_ground_step(world, previous, following, feet):
    """Verify an existing compiler step without changing its state or gait."""
    try:
        return (_support(world,previous,feet) and _clear_body(world,previous,following,feet)
                and _support(world,following,feet))
    except NoDryMotion:
        return False


def _advance(world, state, origin, direction, effort, lane):
    if effort and not (state.shortened and state.supported):
        raise NoDryMotion("active descent input unsupported")
    a = state.horizontal.center(origin)
    feet,_ = _clip(world,a,state.feet,state.vertical)
    cut = feet>state.feet+state.vertical
    following = (_ground_step(state.horizontal,direction,effort,origin,lane) if state.shortened else
                 _passive_air_step(state.horizontal))
    b = following.center(origin)
    if (not _inside(b,lane) or not _inside(_wire_center(b),lane) or not _clear_body(world,a,b,feet)):
        raise NoDryMotion("signed descent sweep unavailable")
    return _Contact(following,feet,_fall_velocity(0. if cut else state.vertical),_support(world,b,feet),cut)


@dataclass(frozen=True, slots=True)
class _Gait:
    look: tuple[float,float]
    effort: float


def _allowed(direction, effort, history):
    return not _forward_reentry_spans((_Gait((0.,_YAW[direction]),effort),),history)


def _touches_floor(world, center, cell):
    x,y,z = cell
    h = _BODY_HALF_WIDTH
    (a,b),(c,d) = _horizontal_envelope(center)
    return ((x,y-1,z) in world.cubes and x-h<a<=b<x+1+h and z-h<c<=d<z+1+h)


def _touches(world, state, origin, cell):
    return (state.supported and state.feet==cell[1]
            and _touches_floor(world,state.horizontal.center(origin),cell))


def _direction(a, b):
    x,z = b[0]-a[0],b[2]-a[2]
    return (x>0)-(x<0),(z>0)-(z<0)


def _descend(world, state, origin, direction, preferred, next_y, lane, history):
    # Reuse only ordinary efforts; a soft pulse is unsafe if it creates
    # the same quickly repeated forward edge at the next contact.
    if not state.shortened:
        return preferred,_advance(world,state,origin,direction,preferred,lane)
    for effort in (preferred,*(v for v in (1.,.75,.5) if v!=preferred)):
        if not _allowed(direction,effort,history):
            continue
        try:
            result = _advance(world,state,origin,direction,effort,lane)
            if not result.supported and _advance(world,result,origin,direction,0.,lane).feet<next_y:
                continue
            return effort,result
        except NoDryMotion:
            continue
    raise NoDryMotion("no ordinary descent effort preserves the next contact")


def _declaration(state, previous, origin, heading, effort):
    # Internal falling carry is not the wire Y delta while packing a
    # supported phase, including the first signed lower clamp.
    if state.supported and (not state.shortened or state.feet>previous.feet
                            or previous.supported and state.feet!=previous.feet):
        raise NoDryMotion("unsupported lower clamp declaration")
    if (not state.supported and (state.shortened and (not previous.supported or state.feet!=previous.feet)
                                 or not state.shortened and (state.feet>=previous.feet or effort))):
        raise NoDryMotion("unsupported falling declaration")
    return _frame(state.horizontal,origin,heading,effort,state.feet,0. if state.supported else state.vertical)


def compile_continuous_descent(nomination, rows, source: _GroundTail, *,
                               max_frames: int, forward_history: tuple[float,...]) -> tuple[DryFrame,...]:
    """One finite tape using the existing arithmetic and ordinary AUTH fields."""
    world = dry_drop_contact(nomination.roles,rows)
    cells,stop = nomination.contacts,nomination.stop
    spans = nomination.prefix.spans
    origin = source.origin
    state = _Contact(source.horizontal,source.feet,source.vertical,True,True)
    x,z = state.horizontal.center(origin)
    heading = _direction(cells[0],cells[1])
    if (world is None or (floor(x),state.feet,floor(z))!=nomination.prefix.cells[0]
            or state.horizontal.carry!=(0.,0.) or not 1<=len(spans)<=2
            or _direction(*spans[-1])!=heading or not _support(world,(x,z),state.feet)
            or any(_direction(a,b)!=heading or b[1]!=a[1]-1 for a,b in zip(cells,cells[1:]))
            or stop[1]!=cells[-1][1] or _direction(cells[-1],stop)!=heading):
        raise NoDryMotion("no exact signed continuation from the preceding neutral")

    frames = []
    history = forward_history

    def keep(after, direction, effort):
        nonlocal history,state
        if len(frames)>=max_frames or not _allowed(direction,effort,history):
            raise NoDryMotion("continuous budget or forward reentry")
        frame = _declaration(after,state,origin,direction,effort)
        frames.append(frame)
        history = forward_tail(history,(frame,))
        state = after

    if len(spans)==2:
        def turn(horizontal,direction,effort,_,lane):
            if horizontal!=state.horizontal:
                raise NoDryMotion("flat prefix lost the exact cursor")
            after = _advance(world,state,origin,direction,effort,lane)
            if (after.feet!=source.feet or not after.supported or not after.shortened):
                raise NoDryMotion("flat prefix lost its support")
            keep(after,direction,effort)
            return after.horizontal
        begin,joint = spans[0]
        for _ in _approach_turn(state.horizontal,origin,begin,joint,heading,step=turn):
            pass

    x,z = state.horizontal.center(origin)
    scope = ((floor(x),0,floor(z)),*cells,stop)
    lane = _lane((min(c[0] for c in scope),0,min(c[2] for c in scope)),
                 (max(c[0] for c in scope),0,max(c[2] for c in scope)))
    last = state
    index = 0
    while len(frames)<max_frames:
        previous = state
        if index<len(cells)-1 and state.supported:
            effort,after = _descend(world,state,origin,heading,1.,cells[index+1][1],lane,history)
        else:
            effort = _effort(state.horizontal,origin,stop,heading) if state.supported else 0.
            if state.supported and not _allowed(heading,effort,history):
                effort = _effort(state.horizontal,origin,stop,heading,choices=_SOFT_EFFORTS)
            after = _advance(world,state,origin,heading,effort,lane)
        keep(after,heading,effort)
        if state.feet<cells[min(index+1,len(cells)-1)][1]:
            raise NoDryMotion("missed the next signed contact")
        if state.supported:
            if state.feet!=cells[index][1]:
                if (index+1>=len(cells) or previous.supported or not state.shortened
                        or not _touches(world,last,origin,cells[index])
                        or not _touches(world,state,origin,cells[index+1])):
                    raise NoDryMotion("modeled landing does not match its signed owner")
                index += 1
            last = state
        if index==len(cells)-1 and state.supported and not effort and state.horizontal.carry==(0.,0.):
            center = state.horizontal.center(origin)
            xx,zz = _horizontal_envelope(center)
            if (not _touches(world,state,origin,stop)
                    or any(hypot(stop[0]+.5-a,stop[2]+.5-b)>_GOAL_RADIUS for a,b in product(xx,zz))
                    or _forward_reentry_spans(frames,forward_history)):
                raise NoDryMotion("continuous stop or gait unavailable")
            return tuple(frames)
    raise NoDryMotion("input_budget")
