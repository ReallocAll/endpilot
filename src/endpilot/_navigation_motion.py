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
_PACK_Y = Struct("<f")
_YAW = {(0, 1): 0., (-1, 0): 90., (0, -1): 180., (1, 0): -90.}
_GROUND_ACCELERATION = .098
_GROUND_DRAG = .55
_AIR_DRAG = .91
_BODY_HALF_WIDTH = .30
_LANE_HALF_WIDTH = .36
_LANE_MARGIN = .02
# Conditional per-axis allowance in the stock dry level model, not an observed error.
_LEVEL_HANDOFF_ERROR = .04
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


class _UnprovedDeparture(NoDryMotion):
    def __init__(self):
        super().__init__("continuation departure timing is unproved")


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
                   choices=_FULL_EFFORTS, eye_offset: float = 1.62):
    heading=_heading(begin,joint)
    lane,overlap=_lane(begin,joint),_lane(joint,joint)
    corner=heading[0]*onward[0]+heading[1]*onward[1]==0
    incoming_axis=0 if heading[0] else 1
    while True:
        effort=_effort(state,origin,joint,heading,choices=choices)
        if not effort and state.carry==(0.,0.):
            raise NoDryMotion("turn stalled")
        state=_ground_step(state,heading,effort,origin,lane)
        yield _frame(state,origin,heading,effort,begin[1],eye_offset=eye_offset)
        center=state.center(origin)
        if (_inside(center,overlap) and _inside(_wire_center(center),overlap)
                and not _effort(state,origin,joint,heading,choices=choices)):
            # Before crossing inputs, shed excess perpendicular carry on the
            # old heading inside the joint, not by restarting from rest.
            while corner and abs(state.carry[incoming_axis])>_GROUND_ACCELERATION*_GROUND_DRAG:
                state=_ground_step(state,heading,0.,origin,overlap)
                yield _frame(state,origin,heading,0.,begin[1],eye_offset=eye_offset)
            return state


def _at_goal(state: _State, origin: XZ, target: Cell) -> bool:
    center=state.center(origin)
    return all(hypot(x-target[0]-.5,z-target[2]-.5)<=_GOAL_RADIUS
               for x,z in (center,_wire_center(center)))


def _flat_frames(route: DryRoute, origin: XZ, state: _State = _State(), *,
                 soft=frozenset(), eye_offset: float = 1.62, resume_error: float = 0.):
    spans=route.spans
    for i,((begin,joint),onward) in enumerate(zip(spans,spans[1:])):
        choices=_SOFT_EFFORTS if i in soft else _FULL_EFFORTS
        state=yield from _approach_turn(state,origin,begin,joint,_heading(*onward),
                                       choices=choices,eye_offset=eye_offset)
        if state.carry==(0.,0.):
            raise NoDryMotion("turn would require a separate restart")
    begin,target=spans[-1]
    heading=_heading(begin,target)
    lane=_lane(begin,target)
    choices=_SOFT_EFFORTS if len(spans)-1 in soft else _FULL_EFFORTS
    while True:
        effort=_effort(state,origin,target,heading,choices=choices)
        state=_ground_step(state,heading,effort,origin,lane)
        yield _frame(state,origin,heading,effort,target[1],eye_offset=eye_offset)
        if not effort and state.carry==(0.,0.):
            if not _at_goal(state,origin,target):
                raise NoDryMotion("outside flat goal after braking")
            center = state.center(origin)
            if resume_error and not all(_resume_goal(p, target, resume_error)
                                        for p in (center, _wire_center(center))):
                raise NoDryMotion("continuation terminal envelope exceeds the goal")
            return


def _fall_velocity(vertical: float) -> float:
    return (vertical - .08) * .98


def _drop_phase(state: _State, origin: XZ, runway: Cell, lip: Cell, target: Cell, heading: Heading, *,
                resume_error: float = 0., eye_offset: float = 1.62, soft_departure: bool = False):
    """One proved dry descent; coast without inventing a new lower origin."""
    y, dy = lip[1], 0.
    lane = _lane(runway, target)
    soft = False
    while True:
        if dy:
            effort = 0.
            state = _State(tuple(a + b for a, b in zip(state.offset, state.carry, strict=True)),
                           tuple(v * _AIR_DRAG for v in state.carry))
            y = max(target[1], y + dy)
            dy = 0. if y == target[1] else _fall_velocity(dy)
        else:
            before_step = state
            previous = before_step.center(origin)
            choices = _SOFT_EFFORTS if soft and y == lip[1] else _FULL_EFFORTS
            effort = _effort(before_step, origin, target, heading, choices=choices)
            state = _ground_step(before_step, heading, effort, origin, lane)
            center = state.center(origin)
            lip_edge = -.5 - _BODY_HALF_WIDTH
            if y == lip[1] and resume_error:
                before = (_remaining(p, lip, heading) for p in (previous, _wire_center(previous)))
                after = tuple(_remaining(p, lip, heading) for p in (center, _wire_center(center)))
                # The entire horizontal uncertainty must agree on the
                # same departure tick, not just the nominal packed pose.
                if min(before) < lip_edge + resume_error:
                    raise _UnprovedDeparture()
                if max(after) < lip_edge - resume_error:
                    dy = _fall_velocity(0.)
                elif min(after) < lip_edge + resume_error:
                    if not soft_departure or soft or effort <= .5:
                        raise _UnprovedDeparture()
                    # Ease off once while still entirely on the upper
                    # support, then keep soft input until leaving it.
                    state = _ground_step(before_step, heading, .5, origin, lane)
                    center = state.center(origin)
                    if any(_remaining(p, lip, heading) < lip_edge + resume_error
                           for p in (center, _wire_center(center))):
                        raise _UnprovedDeparture()
                    effort, soft = .5, True
            elif y == lip[1] and _remaining(center, lip, heading) < lip_edge:
                if _remaining(_wire_center(center), lip, heading) >= lip_edge:
                    raise NoDryMotion("descent departure is not proved at the encoded center")
                dy = _fall_velocity(0.)
        center = state.center(origin)
        wire = _wire_center(center)
        if not _inside(center, lane) or not _inside(wire, lane):
            raise NoDryMotion("outside descent corridor")
        # Both centers leave the upper floor before the first lower pose.
        # The lower lane owns the complete dry landing and straight runout.
        if y < lip[1] and any(_remaining(p, lip, heading) >= -.5 - _BODY_HALF_WIDTH - resume_error
                              for p in (center, wire)):
            raise NoDryMotion("descent still overlaps upper support")
        yield _frame(state, origin, heading, effort, y, dy, eye_offset=eye_offset)
        if not effort and state.carry == (0., 0.) and not dy:
            if y != target[1] or not _at_goal(state, origin, target):
                raise NoDryMotion("outside lower goal after braking")
            if resume_error and not all(
                    _resume_goal(p, target, resume_error)
                    for p in (center, wire)):
                raise NoDryMotion("continuation landing envelope exceeds the goal")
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


def _rise_phase(state: _State, origin: XZ, runway: Cell, lip: Cell, landing: Cell, eye_offset: float,
                *, allow_settled_rise: bool = False):
    heading=_heading(lip,landing)
    try:
        approach = _rise_approach(state,origin,runway,lip,heading)
    except NoDryMotion as error:
        if not allow_settled_rise or str(error) != "no calibrated rise launch":
            raise
        # A continuous ordinary approach may naturally settle at the lip.
        # No new coordinate origin or launch-window permission is invented.
        lane = _lane(runway, lip)
        for _ in range(12):
            effort = _effort(state, origin, lip, heading)
            if not effort and state.carry == (0., 0.):
                break
            state = _ground_step(state, heading, effort, origin, lane)
            yield _frame(state, origin, heading, effort, lip[1], eye_offset=eye_offset)
        return (yield from _settled_rise_launch(state, origin, lip, landing, eye_offset))
    else:
        for state,effort in approach:
            yield _frame(state,origin,heading,effort,lip[1],eye_offset=eye_offset)

    return (yield from _rise_launch_and_land(state, origin, lip, landing, eye_offset))


def _settled_rise_launch(state, origin, lip, landing, eye_offset, *, center_lane=None):
    heading = _heading(lip, landing)
    ready = state.center(origin)
    lanes = (_lane(lip, lip),) if center_lane is None else (_lane(lip, lip), center_lane)
    if (state.carry != (0., 0.) or _effort(state, origin, lip, heading)
            or not all(_inside(p, lane) for p in (ready, _wire_center(ready)) for lane in lanes)):
        raise NoDryMotion("settled rise outside nominal launch")
    for _ in range(7):
        yield _frame(state, origin, heading, 0., lip[1], eye_offset=eye_offset)
    return (yield from _rise_launch_and_land(state, origin, lip, landing, eye_offset,
                                            center_lane=center_lane))


def _rise_launch_and_land(state, origin, lip, landing, eye_offset, *, center_lane=None):
    heading = _heading(lip, landing)
    lane=_lane(lip,landing)
    if center_lane is not None:
        lane = (max(lane[0], center_lane[0]), max(lane[1], center_lane[1]),
                min(lane[2], center_lane[2]), min(lane[3], center_lane[3]))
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


def _approach_spans(state: _State, origin: XZ, spans, heading: Heading, *,
                    eye_offset: float = 1.62):
    for i,(begin,joint) in enumerate(spans):
        onward=_heading(*spans[i+1]) if i+1<len(spans) else heading
        state=yield from _approach_turn(state,origin,begin,joint,onward,eye_offset=eye_offset)
    return state


def _vertical_frames(route: DryRoute, origin: XZ, eye_offset: float, *, resume_error: float = 0.,
                     allow_centered_rise: bool = False, allow_settled_rise: bool = False,
                     opening_rise: bool = False, soft_departure: bool = False):
    """Compose proved phases using one state and one nominal input timeline."""
    cells = route.cells
    runouts = dict(route.proved_drop_runouts)
    ground_eye = eye_offset if resume_error else 1.62
    state = _State()
    start = 0
    for i, (lip, landing) in enumerate(zip(cells, cells[1:])):
        if lip[1] == landing[1]:
            continue
        if i < start or (start and i == start):
            raise NoDryMotion("height transitions need a separate flat approach")
        heading = _heading(lip, landing)
        if landing[1] > lip[1]:
            incoming = _heading(cells[i - 1], lip) if i else None
            if i > start and incoming == heading:
                runway = cells[i - 1]
                state = yield from _approach_spans(state, origin, DryRoute(cells[start:i]).spans, heading)
                state = yield from _rise_phase(state, origin, runway, lip, landing, eye_offset,
                                               allow_settled_rise=allow_settled_rise)
            elif (allow_centered_rise and not resume_error and start == 0
                    and (i == 0 and opening_rise or i > 0
                         and cells[i - 1][1] == lip[1]
                         and sum(a*b for a,b in zip(incoming,heading,strict=True)) == 0)):
                if i > 0:
                    state = yield from _approach_spans(state, origin, DryRoute(cells[:i+1]).spans, heading)
                lane = _lane(lip, lip)
                for _ in range(12):
                    if state.carry == (0., 0.):
                        break
                    state = _ground_step(state, incoming, 0., origin, lane)
                    yield _frame(state, origin, incoming, 0., lip[1], eye_offset=eye_offset)
                if state.carry != (0., 0.):
                    raise NoDryMotion("centered rise did not settle")
                cross = -heading[1], heading[0]
                for center in (state.center(origin), _wire_center(state.center(origin))):
                    if (not _inside(center, lane) or abs(_remaining(center, lip, heading)) > 2**-14
                            or abs(_remaining(center, lip, cross)) > .04):
                        raise NoDryMotion("centered rise outside nominal launch")
                for _ in range(7):
                    yield _frame(state, origin, heading, 0., lip[1], eye_offset=eye_offset)
                state = yield from _rise_launch_and_land(state, origin, lip, landing, eye_offset)
            else:
                raise NoDryMotion("rise requires a same-heading lower approach")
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
            state = yield from _approach_spans(state, origin, upper, heading, eye_offset=ground_eye)
            state = yield from _drop_phase(state, origin, runway, lip, cells[stop], heading,
                                           resume_error=resume_error, eye_offset=ground_eye,
                                           soft_departure=soft_departure)
            start = stop
        if start < len(cells) - 1:
            if _heading(cells[start], cells[start + 1]) == (-heading[0], -heading[1]):
                raise NoDryMotion("height transition cannot restart in reverse")
    if runouts:
        raise NoDryMotion("unused drop runout proof")
    if start < len(cells) - 1:
        yield from _flat_frames(DryRoute(cells[start:]), origin, state,
                                eye_offset=ground_eye, resume_error=resume_error)


def opening_reverse(look: tuple[float, float]) -> Cell:
    """Return the direction opposite a centered stock opening's cardinal look."""
    if look[0] == 0. and look[1] in (0., 90., -90., 180., -180.):
        for (dx, dz), yaw in _YAW.items():
            if (look[1] - yaw) % 360. == 0.:
                return -dx, 0, -dz
    raise NoDryMotion("not a dry centered original opening")


def _check_opening(route, ready, look, max_frames, *, allow_flat_reverse=False, direct_drop=False,
                   reverse_drop_only=False, reverse_rise_only=False, phase_proof=None):
    if len(route.cells)<2 or type(max_frames) is not int or not _OPENING_NEUTRALS<max_frames<=_MAX_PROGRAM_FRAMES:
        raise NoDryMotion("no movement or frame budget")
    x,y,z=route.cells[0]
    origin=x+.5,z+.5
    reverse = opening_reverse(look)
    if (not all(map(isfinite,ready)) or ready[::2]!=origin or abs(ready[1]-1.62-y)>2**-14):
        raise NoDryMotion("not a dry centered original opening")
    changes = [b[1] - a[1] for a, b in zip(route.cells, route.cells[1:])]
    if phase_proof is not None and (not reverse_rise_only or phase_proof.cells != route.cells
            or phase_proof.dependencies != route.sand_dependencies
            or route.cells[1] != (x,y+1,z-1) or tuple(d for d in changes if d) != (1,-1)):
        raise NoDryMotion("experimental phase route unproved")
    if reverse_rise_only and (look != (0., 0.) or allow_flat_reverse or direct_drop or reverse_drop_only
            or phase_proof is None and (route.sand_dependencies or route.cells != ((x,y,z),(x,y+1,z-1)))):
        raise NoDryMotion("reverse rise needs one ordinary centered adjacent step")
    if reverse_drop_only and (look != (0., 0.) or allow_flat_reverse or direct_drop
            or route.sand_dependencies or tuple(dy for dy in changes if dy) != (-1,)
            or changes[0] != 0
            or any(_heading(a, b) != reverse[::2] for a,b in pairwise(route.cells))):
        raise NoDryMotion("reverse descent needs one straight approach and runout")
    if direct_drop and (tuple(dy for dy in changes if dy) != (-2,)
                        or changes[0] != 0 or len(set(_heading(a,b) for a,b in pairwise(route.cells))) != 1):
        raise NoDryMotion("direct descent needs one straight approach and runout")
    allowed = (-2, 0) if direct_drop else (-1, 0, 1)
    if (any(abs(a[0]-b[0])+abs(a[2]-b[2])!=1 for a,b in zip(route.cells,route.cells[1:]))
            or any(dy not in allowed for dy in changes)):
        raise NoDryMotion("unsupported dry route transition")
    drops = [i for i, dy in enumerate(changes) if dy < 0]
    if drops != [i for i, _ in route.proved_drop_runouts]:
        raise NoDryMotion("drop runout is unproved")
    if (_heading(*route.cells[:2]) == reverse[::2]
            and not (reverse_drop_only or reverse_rise_only) and (not allow_flat_reverse or any(changes))):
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
                       max_frames: int=160, allow_flat_reverse: bool=False,
                       allow_centered_rise: bool=False, allow_settled_rise: bool=False,
                       turn_opening_rise: bool=False, direct_drop: bool=False,
                       reverse_drop_only: bool=False, reverse_rise_only: bool=False, phase_proof=None) -> tuple[DryFrame,...]:
    """Compile a bounded original opening; it does not observe standing or arrival."""
    if reverse_rise_only and (not allow_centered_rise or allow_settled_rise or turn_opening_rise):
        raise NoDryMotion("reverse rise needs ordinary centered motion")
    if reverse_drop_only and (allow_centered_rise or allow_settled_rise or turn_opening_rise):
        raise NoDryMotion("reverse descent needs ordinary motion")
    origin=_check_opening(route,ready,look,max_frames,allow_flat_reverse=allow_flat_reverse,
                          direct_drop=direct_drop, reverse_drop_only=reverse_drop_only, reverse_rise_only=reverse_rise_only,
                          phase_proof=phase_proof)

    def build(soft):
        return _bounded_motion(_flat_frames(route,origin,soft=soft),ready,look,max_frames)

    vertical = any(cell[1] != route.cells[0][1] for cell in route.cells)
    if allow_centered_rise and phase_proof is None and (not vertical or any(b[1]-a[1] not in (0, 1)
                                                    for a,b in zip(route.cells,route.cells[1:]))):
        raise NoDryMotion("centered rise needs ordinary ascending phases")
    if allow_settled_rise and (allow_flat_reverse
            or route.cells[-1][1] - route.cells[0][1] < 2
            or any(b[1]-a[1] not in (0, 1) for a,b in zip(route.cells,route.cells[1:]))):
        raise NoDryMotion("settled rise needs ordinary ascending phases")
    if vertical:
        # Match the calibrated stationary +Z launch, or its specifically
        # proved original right-angle or adjacent reverse neutral turn.
        heading = _heading(*route.cells[:2])
        forward = tuple(-v for v in opening_reverse(look)[::2])
        opening_rise = (allow_centered_rise and look == (0., 0.)
                        and (route.cells[-1][1] == route.cells[0][1] + 1 or phase_proof is not None)
                        and route.cells[1][1] == route.cells[0][1] + 1
                        and (heading == forward or reverse_rise_only and heading == opening_reverse(look)[::2]
                             or turn_opening_rise and sum(a*b for a,b in zip(heading,forward,strict=True)) == 0))
        frames = _bounded_motion(_vertical_frames(route, origin, ready[1] - route.cells[0][1],
                                                      allow_centered_rise=allow_centered_rise,
                                                      allow_settled_rise=allow_settled_rise,
                                                      opening_rise=opening_rise),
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


def _resume_goal(center: XZ, target: Cell, error: float) -> bool:
    x, z = center
    return hypot(abs(x - target[0] - .5) + error,
                 abs(z - target[2] - .5) + error) <= _GOAL_RADIUS


def _packed_y(value: float) -> float:
    return _PACK_Y.unpack(_PACK_Y.pack(value))[0]


def _compile_drop_resume(route: DryRoute, terminal: DryFrame, *, max_frames: int,
                         forward_history: tuple[float, ...],
                         allow_double_drop: bool = False,
                         allow_soft_departure: bool = False) -> tuple[DryFrame, ...]:
    """Ordinary drops from a conditionally bounded previous neutral.

    The caller owns definite-write identity, posture, terrain and correction
    guards. This is not observed rest. No opening frames are inserted.
    """
    cells = route.cells
    start, end = cells[0], cells[-1]
    changes = [b[1] - a[1] for a, b in pairwise(cells)]
    if 1 in changes:
        # A .025-wide calibrated rise distance window cannot contain a
        # .08-wide uncertainty interval from this handoff.
        raise NoDryMotion("continuation rise launch envelope unproved")
    drops = [i for i, dy in enumerate(changes) if dy == -1]
    if (any(dy not in (0, -1) for dy in changes)
            or len(drops) != (2 if allow_double_drop else 1)
            or drops != [i for i, _ in route.proved_drop_runouts]
            or any(abs(a[0] - b[0]) + abs(a[2] - b[2]) != 1 for a, b in pairwise(cells))):
        raise NoDryMotion("continuation needs two proved cardinal drops" if allow_double_drop
                          else "continuation needs one proved cardinal drop")
    headings = tuple(_heading(a, b) for a, b in pairwise(cells))
    if (headings[0] == opening_reverse(terminal.look)[::2]
            or any(a * c + b * d < 0 for (a, b), (c, d) in pairwise(headings))):
        raise NoDryMotion("continuation turn outside the supported range")
    if (len(forward_history) != _FORWARD_TAP_TICKS + 1
            or forward_history[-1] != 0.
            or any(effort not in _FULL_EFFORTS for effort in forward_history)):
        raise NoDryMotion("continuation forward history unproved")

    error = .04
    x, eye, z = terminal.position
    origin = (x, z)
    # Existing per-phase lanes inset the nominal center by .38, which
    # contains the .30 body, .02 margin and .04 displacement envelope.
    if _wire_center(origin) != origin or not _resume_goal(origin, start, error):
        raise NoDryMotion("continuation source envelope leaves its stance")
    eye_offset = eye - start[1]
    upper_eye, lower_eye = eye, end[1] + eye_offset
    upper_wire, lower_wire = _packed_y(upper_eye), _packed_y(lower_eye)
    if allow_double_drop:
        middle_eye = start[1] - 1 + eye_offset
        middle_wire = _packed_y(middle_eye)
        if upper_wire - middle_wire != 1. or middle_wire - lower_wire != 1.:
            raise NoDryMotion("continuation packed height changes the support plane")
        planes = ((upper_eye, upper_wire), (middle_eye, middle_wire), (lower_eye, lower_wire))
    else:
        if upper_wire - lower_wire != 1.:
            raise NoDryMotion("continuation packed height changes the support plane")
        planes = ((upper_eye, upper_wire), (lower_eye, lower_wire))

    def build(soft_departure=False):
        phase = 0
        frames = []
        for frame in _vertical_frames(route, origin, eye_offset, resume_error=error,
                                      soft_departure=soft_departure):
            if len(frames) == max_frames:
                raise NoDryMotion("input_budget")
            yy = frame.position[1]
            wire_y = _packed_y(yy)
            top_eye, top_wire = planes[phase]
            next_eye, next_wire = planes[phase + 1]
            if not ((yy == top_eye and wire_y == top_wire)
                    or (yy == next_eye and wire_y == next_wire)
                    or (next_eye < yy < top_eye and next_wire < wire_y < top_wire)):
                raise NoDryMotion("continuation packed height changes descent phase")
            if yy == next_eye and phase + 2 < len(planes):
                phase += 1
            frames.append(frame)
        if (not frames or frames[-1].position[1] != lower_eye
                or frames[-1].effort or frames[-1].delta != (0., 0., 0.)
                or not _resume_goal(frames[-1].position[::2], end, error)):
            raise NoDryMotion("continuation terminal envelope exceeds the goal")
        if _forward_reentry_spans(frames, forward_history):
            raise NoDryMotion("forward_reentry_unproved")
        return tuple(frames)

    try:
        return build()
    except _UnprovedDeparture as original:
        # Only the single drop after a turn has a soft approach profile.
        if not allow_soft_departure or allow_double_drop or len(set(headings[:drops[0]+1])) == 1:
            raise
        try:
            return build(soft_departure=True)
        except NoDryMotion:
            raise original from None


def compile_dry_resume(route: DryRoute, terminal: DryFrame, *, max_frames: int,
                       forward_history: tuple[float, ...],
                       allow_double_drop: bool = False,
                       allow_soft_departure: bool = False) -> tuple[DryFrame, ...]:
    """Model a bounded continuation from a predicted neutral, never observed rest."""
    if len(route.cells) < 2 or type(max_frames) is not int or not 0 < max_frames <= _MAX_PROGRAM_FRAMES:
        raise NoDryMotion("no continuation movement or frame budget")
    if type(terminal) is not DryFrame:
        raise NoDryMotion("continuation requires a previous neutral frame")
    start, end = route.cells[0], route.cells[-1]
    x, eye, z = terminal.position
    if (terminal.effort != 0. or terminal.delta != (0., 0., 0.) or terminal.jump_edge
            or not all(map(isfinite, terminal.position))
            or (int(x // 1), int(z // 1)) != start[::2]
            or abs(eye - 1.62 - start[1]) > 2**-14):
        raise NoDryMotion("continuation needs a nominal neutral stance in its source cell")
    if any(cell[1] != start[1] for cell in route.cells):
        return _compile_drop_resume(route, terminal, max_frames=max_frames,
                                    forward_history=forward_history,
                                    allow_double_drop=allow_double_drop,
                                    allow_soft_departure=allow_soft_departure)
    if allow_double_drop:
        raise NoDryMotion("continuation needs two proved cardinal drops")
    if (route.proved_drop_runouts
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
    error = _LEVEL_HANDOFF_ERROR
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
