"""Compile a dry route into predicted inputs, without sending or claiming an effect."""

from dataclasses import dataclass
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
    distance=_remaining(state.center(origin),target,heading)
    speed=sum(c*d for c,d in zip(state.carry,heading,strict=True))
    desired=distance*(1-_GROUND_DRAG)-speed
    return min(choices,key=lambda effort:abs(desired-_GROUND_ACCELERATION*effort))


def _frame(state: _State, origin: XZ, heading: Heading, effort: float, feet: float) -> DryFrame:
    x,z=_wire_center(state.center(origin))
    return DryFrame((0.,_YAW[heading]),(x,feet+1.62,z),(state.carry[0],0.,state.carry[1]),effort)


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


def _flat_frames(route: DryRoute, origin: XZ, *, soft=frozenset()):
    state=_State()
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
    if any(abs(a[0]-b[0])+abs(a[2]-b[2])!=1 or b[1]!=a[1]
           for a,b in zip(route.cells,route.cells[1:])):
        raise NoDryMotion("unsupported dry route transition")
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


def _forward_reentry_spans(frames):
    previous, last_rise, previous_span = False, -2*_FORWARD_TAP_TICKS, -1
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

    frames=build(frozenset())
    if soft:=_forward_reentry_spans(frames[_OPENING_NEUTRALS:]):
        frames=build(soft)
        if _forward_reentry_spans(frames[_OPENING_NEUTRALS:]):
            raise NoDryMotion("forward_reentry_unproved")
    return frames
