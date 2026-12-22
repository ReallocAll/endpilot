"""Compile a dry route into predicted inputs, without sending or claiming an effect."""

from dataclasses import dataclass, replace
from itertools import chain, pairwise
from math import cos, hypot, isfinite, radians, sin
from struct import Struct

from ._navigation_plan import DryRoute
from ._navigation_terrain import Cell

type XZ = tuple[float, float]
type XYZ = tuple[float, float, float]
type Heading = tuple[int, int]
type Box = tuple[float, float, float, float]

_PACK_XZ = Struct("<2f")
_YAW = {(0, 1): 0., (-1, 0): 90., (0, -1): 180., (1, 0): -90.}
_GROUND_ACCELERATION = .098
_GROUND_DRAG = .55
_AIR_DRAG = .91
_BODY_HALF_WIDTH = .30
_LANE_HALF_WIDTH = .36
_LANE_MARGIN = .02
_GOAL_RADIUS = .12
_OPENING_NEUTRALS = 4
_MAX_PROGRAM_FRAMES = 160
# Stock 1.26.65 intent uses a numeric forward edge and a seven-tick timer.
# Seven separates modeled presses; this is not a server tick clock.
_FORWARD_THRESHOLD = .70710677
_FORWARD_TAP_TICKS = 7
_FULL_EFFORTS = (0.,.5,.75,1.)
_SOFT_EFFORTS = (0.,.5)


class NoDryMotion(ValueError):
    """The bounded nominal model cannot emit a complete motion program."""


@dataclass(frozen=True, slots=True)
class DryFrame:
    look: tuple[float, float]
    position: XYZ  # Eye position as encoded on the wire.
    delta: XYZ
    effort: float
    jump_edge: int = 0

    def packet(self, protocol, tick: int):
        """Encode a caller-supplied session tick; not an ownership grant."""
        if protocol.number!=2225 or type(tick) is not int or not 0<tick<2**64:
            raise ValueError("unsupported movement encoding or tick")
        b = protocol.binding
        pitch, yaw = self.look
        p, y = radians(pitch), radians(yaw)
        x, eye, z = self.position
        dx, dy, dz = self.delta
        facing = b.Vec2(x=pitch, y=yaw)
        axis = b.Vec2(x=0., y=self.effort)
        flags = b.PlayerAuthInputPacket.InputData
        inputs = [flags.UP] if self.effort else []
        if self.jump_edge == 1:
            inputs.extend((flags.JUMPING, flags.JUMP_CURRENT_RAW, flags.JUMP_DOWN,
                           flags.JUMP_PRESSED_RAW, flags.START_JUMPING, flags.WANT_UP))
        elif self.jump_edge == -1:
            inputs.append(flags.JUMP_RELEASED_RAW)
        return b.PlayerAuthInputPacket(
            rot=facing, interact_rotation=facing, y_head_rot=yaw,
            pos=b.Vec3(x=x, y=eye, z=z),
            move=axis, analog_move_vector=axis, raw_move_vector=axis,
            pos_delta=b.Vec3(x=dx, y=dy, z=dz),
            camera_orientation=b.Vec3(x=-sin(y)*cos(p), y=-sin(p), z=cos(y)*cos(p)),
            input_mode=b.InputMode.MOUSE, play_mode=b.ClientPlayMode.NORMAL,
            new_interaction_model=b.NewInteractionModel.CROSSHAIR,
            input_data=inputs,
            client_tick=tick,
        )


@dataclass(frozen=True, slots=True)
class _State:
    offset: XZ = (0., 0.)
    carry: XZ = (0., 0.)

    def center(self, origin: XZ) -> XZ:
        return origin[0]+self.offset[0], origin[1]+self.offset[1]


def _heading(a: Cell, b: Cell) -> Heading:
    x, z = b[0]-a[0], b[2]-a[2]
    return (x>0)-(x<0), (z>0)-(z<0)


def _lane(a: Cell, b: Cell) -> Box:
    return (min(a[0],b[0])+_LANE_MARGIN+_LANE_HALF_WIDTH,
            min(a[2],b[2])+_LANE_MARGIN+_LANE_HALF_WIDTH,
            max(a[0],b[0])+.98-_LANE_HALF_WIDTH,max(a[2],b[2])+.98-_LANE_HALF_WIDTH)


def _inside(point: XZ, lane: Box) -> bool:
    return lane[0]<=point[0]<=lane[2] and lane[1]<=point[1]<=lane[3]


def _wire_center(point: XZ) -> XZ:
    return _PACK_XZ.unpack(_PACK_XZ.pack(*point))


def _ground_step(state: _State, heading: Heading, effort: float, origin: XZ, lane: Box) -> _State:
    dx,dz=(v+_GROUND_ACCELERATION*h*effort for v,h in zip(state.carry,heading,strict=True))
    carry=tuple(0. if abs(v)<.003 else v for v in (_GROUND_DRAG*dx,_GROUND_DRAG*dz))
    next_state=_State((state.offset[0]+dx,state.offset[1]+dz),carry)
    center=next_state.center(origin)
    if not _inside(center,lane) or not _inside(_wire_center(center),lane):
        raise NoDryMotion("predicted movement leaves the clear lane")
    return next_state


def _remaining(point: XZ, target: Cell, heading: Heading) -> float:
    return sum((t+.5-p)*d for t,p,d in zip(target[::2],point,heading,strict=True))


def _effort(state: _State, origin: XZ, target: Cell, heading: Heading, *,
            choices=_FULL_EFFORTS) -> float:
    return _aim_effort(state, origin, (target[0] + .5, target[2] + .5), heading, choices=choices)


def _aim_effort(state: _State, origin: XZ, target: XZ, heading: Heading, *, choices=_FULL_EFFORTS) -> float:
    distance=sum((t-p)*d for t,p,d in zip(target,state.center(origin),heading,strict=True))
    speed=sum(c*d for c,d in zip(state.carry,heading,strict=True))
    desired=distance*(1-_GROUND_DRAG)-speed
    return min(choices,key=lambda effort:abs(desired-_GROUND_ACCELERATION*effort))


def _frame(state: _State, origin: XZ, heading: Heading, effort: float, feet: float,
           vertical: float = 0., jump_edge: int = 0, *, eye_offset: float = 1.62) -> DryFrame:
    x, z = _wire_center(state.center(origin))
    return DryFrame((0., _YAW[heading]), (x, feet + eye_offset, z),
                    (state.carry[0], vertical, state.carry[1]), effort, jump_edge)


def _approach_turn(state: _State, origin: XZ, begin: Cell, joint: Cell, onward: Heading, *,
                   choices=_FULL_EFFORTS):
    heading=_heading(begin,joint)
    lane,overlap=_lane(begin,joint),_lane(joint,joint)
    corner=heading[0]*onward[0]+heading[1]*onward[1]==0
    incoming_axis=0 if heading[0] else 1
    while True:
        effort=_effort(state,origin,joint,heading,choices=choices)
        if not effort and state.carry==(0.,0.):
            raise NoDryMotion("turn stalled")
        state=_ground_step(state,heading,effort,origin,lane)
        yield _frame(state,origin,heading,effort,begin[1])
        center=state.center(origin)
        if (_inside(center,overlap) and _inside(_wire_center(center),overlap)
                and not _effort(state,origin,joint,heading,choices=choices)):
            # Before crossing inputs, shed excess perpendicular carry on the
            # old heading inside the joint, not by restarting from rest.
            while corner and abs(state.carry[incoming_axis])>_GROUND_ACCELERATION*_GROUND_DRAG:
                state=_ground_step(state,heading,0.,origin,overlap)
                yield _frame(state,origin,heading,0.,begin[1])
            return state


def _at_goal(state: _State, origin: XZ, target: Cell) -> bool:
    center=state.center(origin)
    return all(hypot(x-target[0]-.5,z-target[2]-.5)<=_GOAL_RADIUS
               for x,z in (center,_wire_center(center)))


def _flat_frames(route: DryRoute, origin: XZ, state: _State = _State(), *, soft=frozenset()):
    spans=route.spans
    for i,((begin,joint),onward) in enumerate(zip(spans,spans[1:])):
        choices=_SOFT_EFFORTS if i in soft else _FULL_EFFORTS
        state=yield from _approach_turn(state,origin,begin,joint,_heading(*onward),choices=choices)
        if state.carry==(0.,0.):
            raise NoDryMotion("turn would require a separate restart")
    begin,target=spans[-1]
    heading=_heading(begin,target)
    lane=_lane(begin,target)
    choices=_SOFT_EFFORTS if len(spans)-1 in soft else _FULL_EFFORTS
    while True:
        effort=_effort(state,origin,target,heading,choices=choices)
        state=_ground_step(state,heading,effort,origin,lane)
        yield _frame(state,origin,heading,effort,target[1])
        if not effort and state.carry==(0.,0.):
            if not _at_goal(state,origin,target):
                raise NoDryMotion("outside flat goal after braking")
            return


def _fall_velocity(vertical: float) -> float:
    return (vertical - .08) * .98


def _drop_phase(state: _State, origin: XZ, runway: Cell, lip: Cell, target: Cell, heading: Heading):
    """One proved dry descent; coast without inventing a new lower origin."""
    y, dy = lip[1], 0.
    lane = _lane(runway, target)
    while True:
        if dy:
            effort = 0.
            state = _State(tuple(a + b for a, b in zip(state.offset, state.carry, strict=True)),
                           tuple(v * _AIR_DRAG for v in state.carry))
            y = max(target[1], y + dy)
            dy = 0. if y == target[1] else _fall_velocity(dy)
        else:
            effort = _effort(state, origin, target, heading)
            state = _ground_step(state, heading, effort, origin, lane)
            center = state.center(origin)
            lip_edge = -.5 - _BODY_HALF_WIDTH
            if y == lip[1] and _remaining(center, lip, heading) < lip_edge:
                if _remaining(_wire_center(center), lip, heading) >= lip_edge:
                    raise NoDryMotion("descent departure is not proved at the encoded center")
                dy = _fall_velocity(0.)
        center = state.center(origin)
        wire = _wire_center(center)
        if not _inside(center, lane) or not _inside(wire, lane):
            raise NoDryMotion("outside descent corridor")
        # Both centers leave the upper floor before the first lower pose.
        # The lower lane owns the complete dry landing and straight runout.
        if y < lip[1] and any(_remaining(p, lip, heading) >= -.5 - _BODY_HALF_WIDTH
                              for p in (center, wire)):
            raise NoDryMotion("descent still overlaps upper support")
        yield _frame(state, origin, heading, effort, y, dy)
        if not effort and state.carry == (0., 0.) and not dy:
            if y != target[1] or not _at_goal(state, origin, target):
                raise NoDryMotion("outside lower goal after braking")
            return state


def _rise_approach(initial: _State, origin: XZ, runway: Cell, lip: Cell, heading: Heading):
    lane=_lane(runway,lip)
    near,far=.095,.12
    slow,fast=.010,.018
    loss=1-_GROUND_DRAG
    limit=12

    def sample(state):
        distance=_remaining(state.center(origin),lip,heading)
        carry=sum(v*h for v,h in zip(state.carry,heading,strict=True))
        ready=(near<=distance<=far and slow<=carry<=fast
               and all(abs(v-carry*h)<.003 for v,h in zip(state.carry,heading,strict=True)))
        return distance,carry,ready

    # Preserve the calibrated input stream when the original approach works.
    state=initial
    path=[]
    for _ in range(limit):
        distance,carry,ready=sample(state)
        if ready:
            return path
        effort=0. if distance-carry/loss<=.10 else (1. if distance>.80 else .75)
        state=_ground_step(state,heading,effort,origin,lane)
        path.append((state,effort))

    # Rank a few nearby trajectories by their coasting stop, but launch
    # only from the same distance/carry window and through the same lane.
    stop=(near+far)/2-(slow+fast)/(2*loss)
    frontier=[(0.,initial,())]
    for _ in range(limit-1):
        options=[]
        for _,state,path in frontier:
            for effort in (0.,.5,.75,1.):
                try:
                    following=_ground_step(state,heading,effort,origin,lane)
                except NoDryMotion:
                    continue
                if following==state:
                    continue
                distance,carry,ready=sample(following)
                if distance<near and carry>=0.:
                    continue
                next_path=(*path,(following,effort))
                if ready:
                    return next_path
                options.append((abs(distance-carry/loss-stop),following,next_path))
        if not options:
            break
        frontier=sorted(options,key=lambda option:option[0])[:4]
    # A coasting-stop score does not preserve when the approach enters
    # the launch window, or at what speed. After the incumbent search,
    # try a bounded drive, optional weaker drive, then exact neutral coast.
    def repeat(state, path, effort):
        while len(path)<limit-1:
            try:
                following=_ground_step(state,heading,effort,origin,lane)
            except NoDryMotion:
                return
            if following==state:
                return
            path=(*path,(following,effort))
            yield following,path
            state=following

    def coast(state, path):
        for state,path in chain(((state,path),),repeat(state,path,0.)):
            distance,carry,ready=sample(state)
            if ready:
                return path
            if distance<near or carry<slow:
                break
        return None

    for effort in (.5,.75,1.):
        for driven,path in repeat(initial,(),effort):
            if (found:=coast(driven,path)) is not None:
                return found
            for taper in (.5,.75):
                if taper>=effort:
                    break
                for tapered,prefix in repeat(driven,path,taper):
                    if (found:=coast(tapered,prefix)) is not None:
                        return found
    raise NoDryMotion("no calibrated rise launch")


def _rise_phase(state: _State, origin: XZ, runway: Cell, lip: Cell, landing: Cell, eye_offset: float):
    heading=_heading(lip,landing)
    for state,effort in _rise_approach(state,origin,runway,lip,heading):
        yield _frame(state,origin,heading,effort,lip[1],eye_offset=eye_offset)

    lane=_lane(lip,landing)
    y,dy=float(lip[1]),.42
    for tick in range(12):
        effort=.5 if tick==0 else (0. if dy<0 and y+dy<=landing[1] else 1.)
        if tick==0:
            state=_ground_step(state,heading,effort,origin,lane)
        else:
            delta=tuple(v+.02*h*effort for v,h in zip(state.carry,heading,strict=True))
            state=_State(tuple(p+d for p,d in zip(state.offset,delta,strict=True)),
                         tuple(v*_AIR_DRAG for v in delta))
        y_next=y+dy
        center=state.center(origin)
        for p in (center,_wire_center(center)):
            if not _inside(p,lane):
                raise NoDryMotion("outside rise corridor")
            if min(y,y_next)<landing[1] and dy>0 and _remaining(p,lip,heading)<-.5+_BODY_HALF_WIDTH:
                raise NoDryMotion("rising body would hit the ledge")
        if y_next<=landing[1] and dy<0:
            # Clamp to the route's proved upper plane only after entering its support.
            if any(_remaining(p,landing,heading)>.30 for p in (center,_wire_center(center))):
                raise NoDryMotion("predicted rise misses upper support")
            yield _frame(state,origin,heading,effort,landing[1],eye_offset=eye_offset)
            break
        dy=_fall_velocity(dy)
        y=y_next
        yield _frame(state,origin,heading,effort,y,dy,1 if tick==0 else -1 if tick==1 else 0,
                     eye_offset=eye_offset)
    else:
        raise NoDryMotion("rise did not land")

    while state.carry!=(0.,0.):
        state=_ground_step(state,heading,0.,origin,lane)
        yield _frame(state,origin,heading,0.,landing[1],eye_offset=eye_offset)
    if not _at_goal(state,origin,landing):
        raise NoDryMotion("rise did not settle on its upper stance")
    yield _frame(state,origin,heading,0.,landing[1],eye_offset=eye_offset)
    return state


def _approach_spans(state: _State, origin: XZ, spans, heading: Heading):
    for i,(begin,joint) in enumerate(spans):
        onward=_heading(*spans[i+1]) if i+1<len(spans) else heading
        state=yield from _approach_turn(state,origin,begin,joint,onward)
    return state


def _vertical_frames(route: DryRoute, origin: XZ, eye_offset: float):
    """Compose proved phases using one state and one nominal input timeline."""
    cells = route.cells
    runouts = dict(route.proved_drop_runouts)
    state = _State()
    start = 0
    for i, (lip, landing) in enumerate(zip(cells, cells[1:])):
        if lip[1] == landing[1]:
            continue
        if i < start or (start and i == start):
            raise NoDryMotion("height transitions need a separate flat approach")
        heading = _heading(lip, landing)
        if landing[1] > lip[1]:
            if i == start or _heading(cells[i - 1], lip) != heading:
                raise NoDryMotion("rise requires a same-heading lower approach")
            runway = cells[i - 1]
            state = yield from _approach_spans(state, origin, DryRoute(cells[start:i]).spans, heading)
            state = yield from _rise_phase(state, origin, runway, lip, landing, eye_offset)
            start = i + 1
        else:
            length = runouts.pop(i, None)
            if length not in (2, 3) or (length == 3 and (start or i + length != len(cells) - 1)):
                raise NoDryMotion("drop runout is unproved")
            stop = i + length
            if (stop >= len(cells) or any(b[1] != landing[1] or _heading(a, b) != heading
                                           for a, b in zip(cells[i + 1:stop], cells[i + 2:stop + 1]))):
                raise NoDryMotion("no straight continuation after the drop")
            upper = DryRoute(cells[start:i + 1]).spans
            runway = lip
            if upper and _heading(*upper[-1]) == heading:
                runway, upper = upper[-1][0], upper[:-1]
            state = yield from _approach_spans(state, origin, upper, heading)
            state = yield from _drop_phase(state, origin, runway, lip, cells[stop], heading)
            start = stop
        if start < len(cells) - 1:
            if _heading(cells[start], cells[start + 1]) == (-heading[0], -heading[1]):
                raise NoDryMotion("height transition cannot restart in reverse")
    if runouts:
        raise NoDryMotion("unused drop runout proof")
    if start < len(cells) - 1:
        yield from _flat_frames(DryRoute(cells[start:]), origin, state)


def opening_reverse(look: tuple[float, float]) -> Cell:
    """Return the direction opposite a centered stock opening's cardinal look."""
    if look[0] == 0. and look[1] in (0., 90., -90., 180., -180.):
        for (dx, dz), yaw in _YAW.items():
            if (look[1] - yaw) % 360. == 0.:
                return -dx, 0, -dz
    raise NoDryMotion("not a dry centered original opening")


def _check_opening(route, ready, look, max_frames):
    if len(route.cells)<2 or type(max_frames) is not int or not _OPENING_NEUTRALS<max_frames<=_MAX_PROGRAM_FRAMES:
        raise NoDryMotion("no movement or frame budget")
    x,y,z=route.cells[0]
    origin=x+.5,z+.5
    reverse = opening_reverse(look)
    if (not all(map(isfinite,ready)) or ready[::2]!=origin or abs(ready[1]-1.62-y)>2**-14):
        raise NoDryMotion("not a dry centered original opening")
    changes = [b[1] - a[1] for a, b in zip(route.cells, route.cells[1:])]
    if (any(abs(a[0]-b[0])+abs(a[2]-b[2])!=1 for a,b in zip(route.cells,route.cells[1:]))
            or any(dy not in (-1, 0, 1) for dy in changes)):
        raise NoDryMotion("unsupported dry route transition")
    drops = [i for i, dy in enumerate(changes) if dy == -1]
    if drops != [i for i, _ in route.proved_drop_runouts]:
        raise NoDryMotion("drop runout is unproved")
    if _heading(*route.cells[:2]) == reverse[::2]:
        raise NoDryMotion("opening turn outside the supported range")
    return origin


def _bounded_motion(program, ready, look, max_frames):
    frames=[DryFrame(look,ready,(0.,0.,0.),0.)]*_OPENING_NEUTRALS
    for frame in program:
        if len(frames)==max_frames:
            raise NoDryMotion("input_budget")
        frames.append(frame)
    return tuple(frames)


def _forward_reentry_spans(frames, tail=()):
    previous, last_rise, previous_span = False, -2*_FORWARD_TAP_TICKS, -1
    for tick, effort in enumerate(tail, -len(tail)):
        forward = effort > _FORWARD_THRESHOLD
        if forward and not previous:
            last_rise = tick
        previous = forward
    span, yaw = -1,None
    soft=set()
    for tick,frame in enumerate(frames):
        if frame.look[1]!=yaw:
            span+=1
            yaw=frame.look[1]
        forward=frame.effort>_FORWARD_THRESHOLD
        if forward and not previous:
            if tick-last_rise<_FORWARD_TAP_TICKS:
                soft.add(previous_span if previous_span>=0 else span)
            last_rise,previous_span=tick,span
        previous=forward
    return frozenset(soft)



def compile_dry_motion(route: DryRoute, ready: XYZ, look: tuple[float,float], *,
                       max_frames: int=160) -> tuple[DryFrame,...]:
    """Compile a bounded original opening; it does not observe standing or arrival."""
    origin=_check_opening(route,ready,look,max_frames)

    def build(soft):
        return _bounded_motion(_flat_frames(route,origin,soft=soft),ready,look,max_frames)

    vertical = any(cell[1] != route.cells[0][1] for cell in route.cells)
    if vertical:
        frames = _bounded_motion(_vertical_frames(route, origin, ready[1] - route.cells[0][1]),
                                 ready, look, max_frames)
        if _forward_reentry_spans(frames[_OPENING_NEUTRALS:]):
            raise NoDryMotion("forward_reentry_unproved")
        return frames

    frames=build(frozenset())
    if soft:=_forward_reentry_spans(frames[_OPENING_NEUTRALS:]):
        frames=build(soft)
        if _forward_reentry_spans(frames[_OPENING_NEUTRALS:]):
            raise NoDryMotion("forward_reentry_unproved")
    return frames


def forward_tail(previous, frames):
    """Retain only the numeric forward edges from definitely written frames."""
    return (previous + tuple(frame.effort for frame in frames))[-(_FORWARD_TAP_TICKS + 1):]


def compile_dry_resume(route: DryRoute, terminal: DryFrame, *, max_frames: int,
                       forward_history: tuple[float, ...]) -> tuple[DryFrame, ...]:
    """Model level continuation from a predicted neutral, never observed rest."""
    if len(route.cells) < 2 or type(max_frames) is not int or not 0 < max_frames <= _MAX_PROGRAM_FRAMES:
        raise NoDryMotion("no continuation movement or frame budget")
    start, end = route.cells[0], route.cells[-1]
    x, eye, z = terminal.position
    if (terminal.effort != 0. or terminal.delta != (0., 0., 0.) or terminal.jump_edge
            or not all(map(isfinite, terminal.position))
            or (int(x // 1), int(z // 1)) != start[::2]
            or abs(eye - 1.62 - start[1]) > 2**-14):
        raise NoDryMotion("continuation needs a nominal neutral stance in its source cell")
    if (route.proved_drop_runouts or any(cell[1] != start[1] for cell in route.cells)
            or any(abs(a[0] - b[0]) + abs(a[2] - b[2]) != 1 for a, b in pairwise(route.cells))):
        raise NoDryMotion("continuation needs level cardinal legs")
    spans = route.spans
    headings = tuple(_heading(a, b) for a, b in spans)
    if any(a * c + b * d for (a, b), (c, d) in pairwise(headings)):
        raise NoDryMotion("continuation turn needs a right angle")
    if headings[0] == opening_reverse(terminal.look)[::2]:
        raise NoDryMotion("continuation turn outside the supported range")

    # The recovered stock level model carries a conditional .04-block
    # horizontal envelope. A neutral link submission is not evidence of rest.
    error = .04
    inset = _BODY_HALF_WIDTH + .02 + error
    lanes = tuple((min(a[0], b[0]) + inset, min(a[2], b[2]) + inset,
                   max(a[0], b[0]) + 1 - inset, max(a[2], b[2]) + 1 - inset)
                  for a, b in spans)
    origin = x, z
    if not _inside(origin, lanes[0]):
        raise NoDryMotion("continuation source envelope leaves the dry lane")

    def build(soft):
        previous = origin
        frames = []
        for frame in _flat_frames(route, origin, soft=soft):
            if len(frames) == max_frames:
                raise NoDryMotion("input_budget")
            xx, _, zz = frame.position
            center = xx, zz
            # Both endpoints must share a convex lane; separate membership
            # cannot prove the continuous sweep through an inside corner.
            if not any(_inside(previous, lane) and _inside(center, lane) for lane in lanes):
                raise NoDryMotion("continuation envelope leaves the dry lane")
            frames.append(replace(frame, position=(xx, eye, zz)))
            previous = center
        xx, _, zz = frames[-1].position
        if hypot(abs(xx - end[0] - .5) + error, abs(zz - end[2] - .5) + error) > _GOAL_RADIUS:
            raise NoDryMotion("continuation terminal envelope exceeds the goal")
        return tuple(frames)

    frames = build(frozenset())
    if soft := _forward_reentry_spans(frames, forward_history):
        frames = build(soft)
        if _forward_reentry_spans(frames, forward_history):
            raise NoDryMotion("forward_reentry_unproved")
    return frames
