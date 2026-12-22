"""Compile a dry route into predicted inputs, without sending or claiming an effect."""

from dataclasses import dataclass, field, replace
from enum import Enum
from functools import cache
from itertools import chain, pairwise
from math import ceil, cos, floor, hypot, isfinite, radians, sin
from struct import Struct

from ._navigation_plan import DryRoute
from ._navigation_terrain import Cell, _DryDropContact, standing_box

type XZ = tuple[float, float]
type XYZ = tuple[float, float, float]
type Heading = tuple[int, int]
type Box = tuple[float, float, float, float]
type _WorldBox = tuple[float, float, float, float, float, float]

_PACK_XZ = Struct("<2f")
_PACK_Y = Struct("<f")
_YAW = {(0, 1): 0., (-1, 0): 90., (0, -1): 180., (1, 0): -90.}
_GROUND_ACCELERATION = .098
_GROUND_DRAG = .55
_AIR_DRAG = .91
_BODY_HALF_WIDTH = .30
_LANE_HALF_WIDTH = .36
_LANE_MARGIN = .02
_GOAL_RADIUS = .12
_RESUME_HORIZONTAL_ERROR = .04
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
    _drop_cursor: '_DropCursor | None' = field(default=None, repr=False, compare=False, kw_only=True)
    _contact_tail: '_GroundTail | None' = field(default=None, repr=False, compare=False, kw_only=True)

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
        if self.jump_edge==1:
            inputs.extend((flags.JUMPING, flags.JUMP_CURRENT_RAW, flags.JUMP_DOWN,
                           flags.JUMP_PRESSED_RAW, flags.START_JUMPING, flags.WANT_UP))
        elif self.jump_edge==-1:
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


@dataclass(frozen=True, slots=True)
class _GroundTail:
    """Exact nominal state from a proved clamp and unbroken grounded suffix."""

    horizontal: _State
    origin: XZ
    feet: float
    vertical: float


class _DropStage(Enum):
    APPROACH = "approach"
    DEPARTING = "departing"
    FALLING = "falling"
    LOWER_CLAMP = "lower_clamp"
    RUNOUT = "runout"


@dataclass(frozen=True, slots=True)
class _DropCursor:
    """Unrounded compiler state; stage is nominal, never observed contact."""

    horizontal: _State
    origin: XZ
    feet_y: float
    vertical_carry: float
    stage: _DropStage
    signed_y_shortened: bool | None = None  # Geometry-model evidence only.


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


def _effort(state: _State, origin: XZ, target: Cell, heading: Heading, shift: float=0., *,
            choices=_FULL_EFFORTS) -> float:
    distance=_remaining(state.center(origin),target,heading)+shift
    speed=sum(c*d for c,d in zip(state.carry,heading,strict=True))
    desired=distance*(1-_GROUND_DRAG)-speed
    return min(choices,key=lambda effort:abs(desired-_GROUND_ACCELERATION*effort))


def _frame(state: _State, origin: XZ, heading: Heading, effort: float, feet: float,
           vertical: float=0., jump_edge: int=0, *, eye_offset: float=1.62,
           _drop_cursor: _DropCursor | None=None) -> DryFrame:
    x,z=_wire_center(state.center(origin))
    return DryFrame((0.,_YAW[heading]),(x,feet+eye_offset,z),(state.carry[0],vertical,state.carry[1]),
                    effort,jump_edge,_drop_cursor=_drop_cursor)


def _approach_turn(state: _State, origin: XZ, begin: Cell, joint: Cell, onward: Heading, *,
                   step=None, shift=0., choices=_FULL_EFFORTS):
    step=_ground_step if step is None else step
    heading=_heading(begin,joint)
    lane,overlap=_lane(begin,joint),_lane(joint,joint)
    corner=heading[0]*onward[0]+heading[1]*onward[1]==0
    incoming_axis=0 if heading[0] else 1
    while True:
        effort=_effort(state,origin,joint,heading,shift,choices=choices)
        if not effort and state.carry==(0.,0.):
            raise NoDryMotion("turn stalled")
        state=step(state,heading,effort,origin,lane)
        yield _frame(state,origin,heading,effort,begin[1])
        center=state.center(origin)
        if (_inside(center,overlap) and _inside(_wire_center(center),overlap)
                and not _effort(state,origin,joint,heading,shift,choices=choices)):
            # Before crossing inputs, shed excess perpendicular carry on the
            # old heading inside the joint, not by restarting from rest.
            while corner and abs(state.carry[incoming_axis])>_GROUND_ACCELERATION*_GROUND_DRAG:
                state=step(state,heading,0.,origin,overlap)
                yield _frame(state,origin,heading,0.,begin[1])
            return state


def _at_goal(state: _State, origin: XZ, target: Cell) -> bool:
    center=state.center(origin)
    return all(hypot(x-target[0]-.5,z-target[2]-.5)<=_GOAL_RADIUS
               for x,z in (center,_wire_center(center)))


def _shallow_contact(previous: XZ, desired: XZ, heading: Heading, upper: Cell) -> bool:
    """Resolve the first collision in an already-proved clear full-width lane."""
    axis=0 if heading[0] else 1
    sign=heading[axis]
    face=sign*(upper[::2][axis]+(1 if sign<0 else 0))
    def leading(point):
        return sign*point[axis]+_BODY_HALF_WIDTH
    ideal, packed=leading(desired),leading(_wire_center(desired))
    if min(ideal,packed)<=face<max(ideal,packed):
        raise NoDryMotion("packed movement disagrees with shallow contact")
    if ideal<=face:
        return False
    # The ordinary lower move clips on this face. Lift by the proved
    # difference into the clear upper sweep, move forward, and land on
    # the upper face only with positive overlap and increased progress.
    clipped=min(ideal,face)
    if (max(leading(previous),leading(_wire_center(previous)))>clipped
            or min(ideal,packed)<=clipped):
        raise NoDryMotion("shallow contact has no greater supported advance")
    return True


def _flat_frames(route: DryRoute, origin: XZ, state: _State = _State(), *,
                 eye_offset: float=1.62, step=None, turn_shift=None, soft=frozenset()):
    step=_ground_step if step is None else step
    spans=route.spans
    for i,((begin,joint),onward) in enumerate(zip(spans,spans[1:])):
        shift=0. if turn_shift is None else turn_shift(begin,onward)
        choices=_SOFT_EFFORTS if i in soft else _FULL_EFFORTS
        state=yield from _approach_turn(state,origin,begin,joint,_heading(*onward),
                                       step=step,shift=shift,choices=choices)
        if state.carry==(0.,0.):
            raise NoDryMotion("turn would require a separate restart")
    begin,target=spans[-1]
    heading=_heading(begin,target)
    lane=_lane(begin,target)
    feet=target[1] if route.feet_plane is None else route.feet_plane
    choices=_SOFT_EFFORTS if len(spans)-1 in soft else _FULL_EFFORTS
    while True:
        effort=_effort(state,origin,target,heading,choices=choices)
        previous=state
        state=step(state,heading,effort,origin,lane)
        upper=route.shallow_upper
        if (upper is not None and feet!=upper[1]
                and _shallow_contact(previous.center(origin),state.center(origin),heading,upper)):
            feet=upper[1]
        yield _frame(state,origin,heading,effort,feet,eye_offset=eye_offset)
        if not effort and state.carry==(0.,0.):
            if upper is not None and feet!=upper[1] or not _at_goal(state,origin,target):
                raise NoDryMotion("outside flat goal after braking")
            return


def _fall_velocity(vertical: float) -> float:
    return (vertical-.08)*.98


def _passive_air_step(state: _State) -> _State:
    """Existing modeled horizontal coast, without contact or air steering."""
    return _State(tuple(a+b for a,b in zip(state.offset,state.carry,strict=True)),
                  tuple(v*_AIR_DRAG for v in state.carry))


def _drop_tick(state: _State, y: float, dy: float, origin: XZ, lane: Box,
               lip: Cell, target: Cell, heading: Heading, *, resume_error: float=0.,
               contact: _DryDropContact | None=None) -> tuple[_DropCursor,float]:
    """Advance one compiler tick of an already-proved dry descent."""
    shortened=None
    if dy:
        effort=0.
        previous=state
        state=_passive_air_step(state)
        if resume_error and y==lip[1]:
            center=state.center(origin)
            # The first lower-position frame must clear the upper
            # floor even with the retained horizontal uncertainty.
            # It does not establish the server's exact fall tick.
            lip_edge=-.5-_BODY_HALF_WIDTH
            if any(_remaining(p,lip,heading)+resume_error>=lip_edge
                   for p in (center,_wire_center(center))):
                raise NoDryMotion("continuation descent still overlaps the upper floor")
        wanted=y+dy
        nominal=max(target[1],wanted)
        # Only the old whole-scope dry proof is eligible. Exact signed contact
        # may certify the same transition, not change existing admission.
        if contact is not None:
            before=previous.center(origin)
            expected=nominal,nominal==target[1]
            clipped=contact.clip_y(before,y,dy)
            if clipped is not None and clipped==expected and clipped==contact.clip_y(_wire_center(before),y,dy):
                after=state.center(origin)
                if not expected[1] or all(
                        contact.clip_y(p,nominal,dy)==expected for p in (after,_wire_center(after))):
                    nominal=clipped[0]
                    shortened=nominal>wanted
        y=nominal
        stage=_DropStage.LOWER_CLAMP if y==target[1] else _DropStage.FALLING
        dy=0. if y==target[1] else _fall_velocity(dy)
    else:
        effort=_effort(state,origin,target,heading)
        state=_ground_step(state,heading,effort,origin,lane)
        if y==lip[1] and _remaining(state.center(origin),lip,heading)<-.5-_BODY_HALF_WIDTH:
            dy=_fall_velocity(0.)
        stage=(_DropStage.DEPARTING if dy else
               _DropStage.APPROACH if y==lip[1] else _DropStage.RUNOUT)
    center=state.center(origin)
    if not _inside(center,lane) or not _inside(_wire_center(center),lane):
        raise NoDryMotion("outside descent corridor")
    return _DropCursor(state,origin,y,dy,stage,shortened),effort


def _drop_phase(state: _State, origin: XZ, runway: Cell, lip: Cell, target: Cell, heading: Heading, *,
                resume_error: float=0., contact: _DryDropContact | None=None, signed_landing: Cell | None=None):
    y,dy=lip[1],0.
    lane=_lane(runway,target)
    certified, falls = False, 0
    if signed_landing is not None:
        from ._navigation_contact import _signed_ground_step, _touches_floor

    while True:
        previous=state
        cursor,effort=_drop_tick(state,y,dy,origin,lane,lip,target,heading,
                                 resume_error=resume_error,contact=contact)
        state,y,dy=cursor.horizontal,cursor.feet_y,cursor.vertical_carry
        if signed_landing is not None:
            after=state.center(origin)
            if cursor.stage is _DropStage.LOWER_CLAMP:
                certified=(falls>=2 and cursor.signed_y_shortened is True and y==signed_landing[1]
                           and _touches_floor(contact,after,signed_landing)
                           and _signed_ground_step(contact,after,after,y))
            elif cursor.stage is _DropStage.RUNOUT and certified:
                certified=_signed_ground_step(contact,previous.center(origin),after,y)
            if cursor.stage is _DropStage.FALLING:
                falls=falls+1 if cursor.signed_y_shortened is False else 0
        yield _frame(state,origin,heading,effort,y,dy,_drop_cursor=cursor)
        if not effort and state.carry==(0.,0.) and not dy:
            if y!=target[1] or not _at_goal(state,origin,target):
                raise NoDryMotion("outside lower goal after braking")
            return state,certified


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


def _route_frames(route: DryRoute, origin: XZ, eye_offset: float, *, resume_error: float=0.):
    cells=route.cells
    state=_State()
    start=0
    certified=False
    for i,(lip,landing) in enumerate(zip(cells,cells[1:])):
        if i<start or lip[1]==landing[1]:
            continue
        heading=_heading(lip,landing)
        if start and i==start:
            raise NoDryMotion("height transitions need a separate flat approach")
        if landing[1]>lip[1]:
            if i==start or _heading(cells[i-1],lip)!=heading:
                raise NoDryMotion("rise requires a same-heading lower approach")
            runway=cells[i-1]
            lower=DryRoute(cells[start:i]).spans
            state=yield from _approach_spans(state,origin,lower,heading)
            state=yield from _rise_phase(state,origin,runway,lip,landing,eye_offset)
            certified=False
            start=i+1
        else:
            # A composed drop owns only the marked two-cell runout. Do
            # not infer use of a third coast cell from later flat travel.
            if route.proved_drop_runout is None:
                stop=len(cells)-1
                if start or stop-i not in (2,3):
                    raise NoDryMotion("drop runout is unproved")
            elif route.proved_drop_runout==2:
                stop=i+2
            else:
                raise NoDryMotion("drop runout is unproved")
            if (stop>=len(cells) or any(b[1]!=landing[1] or _heading(a,b)!=heading
                                      for a,b in zip(cells[i+1:stop],cells[i+2:stop+1]))):
                raise NoDryMotion("no straight continuation after the drop")
            upper=DryRoute(cells[start:i+1]).spans
            runway=lip
            if upper and _heading(*upper[-1])==heading:
                runway,upper=upper[-1][0],upper[:-1]
            state=yield from _approach_spans(state,origin,upper,heading)
            match=route._drop_contact
            contact=match[1] if match is not None and match[0]==lip else None
            state,certified=yield from _drop_phase(
                state,origin,runway,lip,cells[stop],heading,resume_error=resume_error,contact=contact,
                signed_landing=landing if contact is not None and route._continuation_owners else None)
            start=stop
        if start<len(cells)-1:
            onward=_heading(cells[start],cells[start+1])
            if onward==(-heading[0],-heading[1]):
                raise NoDryMotion("height transition cannot restart in reverse")
    if start<len(cells)-1:
        tail=DryRoute(cells[start:])
        if not certified:
            yield from _flat_frames(tail,origin,state)
            return
        from ._navigation_contact import _signed_ground_step

        plane=cells[start][1]

        def checked_ground(previous, heading, effort, base, lane):
            nonlocal certified,state
            state=_ground_step(previous,heading,effort,base,lane)
            certified=certified and _signed_ground_step(contact,previous.center(base),state.center(base),plane)
            return state

        for frame in _flat_frames(tail,origin,state,step=checked_ground):
            if certified and not frame.effort and state.carry==(0.,0.):
                frame=replace(frame,_contact_tail=_GroundTail(state,origin,plane,_fall_velocity(0.)))
            yield frame


def opening_reverse(look: tuple[float, float]) -> Cell:
    """Return the direction opposite a centered stock opening's cardinal look."""
    if look[0] == 0. and look[1] in (0., 90., -90., 180., -180.):
        for (dx, dz), yaw in _YAW.items():
            if (look[1] - yaw) % 360. == 0.:
                return -dx, 0, -dz
    raise NoDryMotion("not a dry centered original opening")


def _check_opening(route, ready, look, max_frames, allow_flat_reverse):
    if len(route.cells)<2 or type(max_frames) is not int or not _OPENING_NEUTRALS<max_frames<=_MAX_PROGRAM_FRAMES:
        raise NoDryMotion("no movement or frame budget")
    x,y,z=route.cells[0]
    origin=x+.5,z+.5
    reverse = opening_reverse(look)
    if (not all(map(isfinite,ready)) or ready[::2]!=origin or abs(ready[1]-1.62-y)>2**-14):
        raise NoDryMotion("not a dry centered original opening")
    if any(abs(a[0]-b[0])+abs(a[2]-b[2])!=1 or b[1]-a[1] not in (-1,0,1)
           for a,b in zip(route.cells,route.cells[1:])):
        raise NoDryMotion("unsupported dry route transition")
    if (_heading(*route.cells[:2]) == reverse[::2]
            and (not allow_flat_reverse or route.cells[0][1]!=route.cells[1][1])):
        raise NoDryMotion("opening turn outside the supported range")
    return origin,reverse


def _bounded_motion(program, ready, look, max_frames):
    frames=[DryFrame(look,ready,(0.,0.,0.),0.)]*_OPENING_NEUTRALS
    for frame in program:
        if len(frames)==max_frames:
            raise NoDryMotion("input_budget")
        frames.append(frame)
    return tuple(frames)


def _forward_reentry_spans(frames, tail):
    previous, last_rise, previous_span = False, -2*_FORWARD_TAP_TICKS, -1
    for tick,effort in enumerate(tail,-len(tail)):
        forward=effort>_FORWARD_THRESHOLD
        if forward and not previous:
            last_rise=tick
        previous=forward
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


def forward_tail(tail, frames):
    # Only advance history after definitive writes. Include one pre-edge
    # sample so clipping a long held input cannot invent a recent press.
    return (tail+tuple(frame.effort for frame in frames))[-(_FORWARD_TAP_TICKS+1):]


def _walk_program(build, tail, *, level, opening=0):
    frames=build(frozenset())
    if tail is None or not (soft:=_forward_reentry_spans(frames[opening:],tail)):
        return frames
    if level:
        frames=build(soft)
        if not _forward_reentry_spans(frames[opening:],tail):
            return frames
    raise NoDryMotion("forward_reentry_unproved")


def compile_dry_motion(route: DryRoute, ready: XYZ, look: tuple[float, float], *,
                       max_frames: int, allow_flat_reverse: bool=False,
                       forward_history=None) -> tuple[DryFrame, ...]:
    """Model one action from original centered READY; not a continuing session pose."""
    origin,reverse=_check_opening(route,ready,look,max_frames,allow_flat_reverse)
    y=route.cells[0][1]
    eye_offset=ready[1]-y
    if route.feet_plane is None:
        program=_route_frames(route,origin,eye_offset)
    else:
        # Preserve the original wire eye offset exactly. The four original
        # neutrals stay unchanged; neither their submission nor this model
        # observes landing. The first moving frame is predicted at the floor.
        upper=route.shallow_upper
        planes=(route.feet_plane,) if upper is None else (route.feet_plane,y)
        if (route.feet_plane!=y-1/16 or len(route.spans)!=1 or route.spans[0][1][1]!=y
                or upper is not None and upper not in route.cells[1:]
                or _heading(*route.cells[:2])!=tuple(-d for d in reverse[::2])
                or any(_PACK_Y.unpack(_PACK_Y.pack(p+eye_offset))[0]!=p+eye_offset for p in planes)):
            raise NoDryMotion("fractional standing program outside the supported opening")
        program=_flat_frames(route,origin,eye_offset=eye_offset)
    level=route.feet_plane is None and all(cell[1]==y for cell in route.cells)

    def build(soft):
        return _bounded_motion(_flat_frames(route,origin,soft=soft) if soft else program,
                               ready,look,max_frames)

    return _walk_program(build,forward_history,level=level,opening=_OPENING_NEUTRALS)


@dataclass(frozen=True, slots=True)
class _FlatClearance:
    """Exact placed dry shapes, with absent rows unknown, not empty.

    A caller must separately prove the full floors' ordinary drag and keep
    every shape dependency (including contextual neighbors) under a lease.
    """
    full_floors: frozenset[Cell]
    shapes: tuple[tuple[Cell, tuple[_WorldBox, ...]], ...]
    opaque: tuple[tuple[Cell, tuple[_WorldBox, ...]], ...] = ()


def _sweep_checker(clearance: _FlatClearance, y: int):
    if (type(clearance.full_floors) is not frozenset or type(clearance.shapes) is not tuple
            or type(clearance.opaque) is not tuple or len(clearance.shapes)+len(clearance.opaque)>4096):
        raise NoDryMotion("clearance needs bounded immutable proof")
    owned={}
    opaque=set()
    for entries,is_opaque in ((clearance.shapes,False),(clearance.opaque,True)):
        for cell,boxes in entries:
            if (type(cell) is not tuple or len(cell)!=3 or any(type(k) is not int for k in cell)
                    or cell in owned or type(boxes) is not tuple or is_opaque and not boxes or any(
                    type(box) is not tuple or len(box)!=6 or
                    not all(k<=lo<hi<=k+(1.5 if is_opaque and axis==1 else 1)
                            for axis,(k,lo,hi) in enumerate(zip(cell,box[:3],box[3:],strict=True)))
                    for box in boxes)):
                raise NoDryMotion("clearance requires bounded shapes")
            owned[cell]=boxes
            if is_opaque:
                opaque.add(cell)
    if clearance.full_floors & opaque:
        raise NoDryMotion("opaque bounds cannot prove support")

    radius=_LANE_HALF_WIDTH+_LANE_MARGIN

    def check(a, b):
        points=(a,b,_wire_center(a),_wire_center(b))
        xs,zs=zip(*points,strict=True)
        x0,z0,x1,z1=min(xs)-radius,min(zs)-radius,max(xs)+radius,max(zs)+radius
        roles=standing_box((floor(x0),y,floor(z0)),(ceil(x1)-1,y,ceil(z1)-1))
        if not roles.owners<=owned.keys() or not roles.support<=clearance.full_floors:
            raise NoDryMotion("swept clearance or support is unproved")
        for x,h,z in roles.support:
            if owned[x,h,z]!=((x,h,z,x+1,h+1,z+1),):
                raise NoDryMotion("swept support is not full width")
        for cell in roles.owners:
            if cell in opaque:
                x,_,z=cell
                # A conservative envelope proves only owner-column
                # noncontact, including for taller fences below the feet.
                if x<=x1 and x0<=x+1 and z<=z1 and z0<=z+1:
                    raise NoDryMotion("body sweep touches an opaque owner")
                continue
            for u,v,w,i,j,k in owned[cell]:
                # Keep the existing two-cell body envelope; floor/ceiling
                # plane boundaries do not occupy a body cell.
                if v<y+2 and y<j and u<=x1 and x0<=i and w<=z1 and z0<=k:
                    raise NoDryMotion("body sweep intersects a placed shape")
        return roles.owners
    return check


@cache
def _settled_half_pulse() -> float:
    state=_State()
    origin=(.5,.5)
    lane=_lane((0,0,0),(0,0,0))
    state=_ground_step(state,(1,0),.5,origin,lane)
    while state.carry!=(0.,0.):
        state=_ground_step(state,(0,0),0.,origin,lane)
    return state.offset[0]


def _span_clearance(check, start: Cell, end: Cell, *, exclude=None) -> Heading:
    """Select a covered waypoint lane, not an executable motion guarantee."""
    dx,dz=_heading(start,end)
    origin=(start[0]+.5,start[2]+.5)
    goal=(end[0]+.5,end[2]+.5)
    sides=((0,0),(-dz,dx),(dz,-dx)) if dx or dz else ((0,0),)
    for side in sides:
        if side==exclude:
            continue
        shift=_settled_half_pulse() if side!=(0,0) else 0.
        a=tuple(v+s*shift for v,s in zip(origin,side,strict=True))
        b=tuple(v+s*shift for v,s in zip(goal,side,strict=True))
        try:
            check(a,b)
        except NoDryMotion:
            continue
        return side
    raise NoDryMotion("no proved waypoint lane")


def _compile_flat_clearance(route: DryRoute, ready: XYZ, look: tuple[float, float],
                            clearance: _FlatClearance, *, max_frames: int,
                            allow_flat_reverse: bool=False, swept_owners=None) -> tuple[DryFrame, ...]:
    """Translate proved level waypoint lanes into one swept tick program."""
    origin,reverse=_check_opening(route,ready,look,max_frames,allow_flat_reverse)
    start=route.cells[0]
    spans=route.spans
    headings=tuple(_heading(a,b) for a,b in spans)
    if (route.feet_plane is not None or route.shallow_upper is not None
            or route.proved_drop_runout is not None or any(c[1]!=start[1] for c in route.cells)
            or any(sum(a*b for a,b in zip(h,j,strict=True)) for h,j in pairwise(headings))):
        raise NoDryMotion("clearance requires level spans and right-angle turns")
    check=_sweep_checker(clearance,start[1])
    touched=set(check(origin,origin))
    lanes={(a,b):_span_clearance(check,a,b,exclude=reverse[::2] if i==0 and not allow_flat_reverse else None)
           for i,(a,b) in enumerate(spans)}

    def step(state, heading, effort, origin, lane):
        following=_ground_step(state,heading,effort,origin,lane)
        touched.update(check(state.center(origin),following.center(origin)))
        return following

    def turn_shift(begin, onward):
        # A turn's incoming axis is the next span's lateral axis. Aim
        # the existing brake at that lane instead of adding a sideways
        # pulse on top of residual incoming velocity.
        heading=_heading(begin,onward[0])
        return _settled_half_pulse()*sum(a*b for a,b in zip(heading,lanes[onward],strict=True))

    def program():
        state=_State()
        if (side:=lanes[spans[0]])!=(0,0):
            state=step(state,side,.5,origin,_lane(start,start))
            yield _frame(state,origin,side,.5,start[1])
        yield from _flat_frames(route,origin,state,step=step,turn_shift=turn_shift)

    frames=_bounded_motion(program(),ready,look,max_frames)
    if swept_owners is not None:
        swept_owners.update(touched)
    return frames


def compile_dry_resume(route: DryRoute, terminal: DryFrame, *, max_frames: int,
                       forward_history=None) -> tuple[DryFrame, ...]:
    """Model a bounded dry continuation from a predicted pause, not confirmed rest."""
    if len(route.cells)<2 or type(max_frames) is not int or not 0<max_frames<=_MAX_PROGRAM_FRAMES:
        raise NoDryMotion("no continuation movement or frame budget")
    start,end=route.cells[0],route.cells[-1]
    x,eye,z=terminal.position
    if (terminal.effort!=0. or terminal.delta!=(0.,0.,0.) or terminal.jump_edge!=0
            or not all(map(isfinite,terminal.position))
            or (int(x//1),int(z//1))!=start[::2] or abs(eye-1.62-start[1])>2**-14):
        raise NoDryMotion("continuation needs a nominal neutral stance in its source cell")
    changes=tuple(b[1]-a[1] for a,b in pairwise(route.cells) if a[1]!=b[1])
    if changes and (changes!=(-1,) or route.feet_plane is not None or route.shallow_upper is not None):
        raise NoDryMotion("continuation needs level terrain or one proved unit drop")
    retained_y=start[1]
    spans=(DryRoute(tuple((a,retained_y,b) for a,_,b in route.cells)).spans if changes else route.spans)
    if any(abs(a[0]-b[0])+abs(a[2]-b[2])!=1 for a,b in pairwise(route.cells)):
        raise NoDryMotion("continuation needs cardinal legs")
    headings=tuple(_heading(a,b) for a,b in spans)
    if any(a*c+b*d for (a,b),(c,d) in pairwise(headings)):
        raise NoDryMotion("continuation turn needs a right angle")
    if headings[0]==opening_reverse(terminal.look)[::2]:
        raise NoDryMotion("continuation turn outside the supported range")

    # Conditional horizontal hypothesis only; a quiet link does not prove it.
    error=_RESUME_HORIZONTAL_ERROR
    inset=_BODY_HALF_WIDTH+.02+error
    lanes=tuple((min(a[0],b[0])+inset,min(a[2],b[2])+inset,
                 max(a[0],b[0])+1-inset,max(a[2],b[2])+1-inset)
                for a,b in spans)
    origin=x,z
    if not _inside(origin,lanes[0]):
        raise NoDryMotion("continuation source envelope leaves the dry lane")
    def build(soft):
        previous=origin
        frames=[]
        # The caller still owns the exact dry geometry for both planes and
        # the drop phases. We only synthesize the same nominal control.
        program=(_route_frames(route,origin,eye-retained_y,resume_error=error)
                 if changes else _flat_frames(route,origin,soft=soft))
        for frame in program:
            if len(frames)==max_frames:
                raise NoDryMotion("input_budget")
            xx,yy,zz=frame.position
            center=xx,zz
            # Endpoints must share one convex lane; separate membership cannot
            # prove the continuous sweep through the inside of a corner.
            if not any(_inside(previous,lane) and _inside(center,lane) for lane in lanes):
                raise NoDryMotion("continuation envelope leaves the dry lane")
            y=eye+(yy-(retained_y+1.62)) if changes else eye
            frames.append(replace(frame,position=(xx,y,zz)))
            previous=center
        xx,_,zz=frames[-1].position
        if hypot(abs(xx-end[0]-.5)+error,abs(zz-end[2]-.5)+error)>_GOAL_RADIUS:
            raise NoDryMotion("continuation terminal envelope exceeds the goal")
        return tuple(frames)

    return _walk_program(build,forward_history,level=not changes and route.feet_plane is None
                         and route.shallow_upper is None)
