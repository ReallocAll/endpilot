"""Level candidates over one current signed shape and exclusion view."""

from itertools import islice

from ._navigation_actor_bounds import opaque_actor_bound
from ._navigation_motion import (
    NoDryMotion, _FlatClearance, _compile_flat_clearance, _span_clearance, _sweep_checker,
)
from ._navigation_plan import NoDryRoute, _Search
from ._navigation_terrain import _UNIT, _contained, _dry_body_cover, _dry_primary, _dry_states, _full_dry_floor
from .block_data import _is_falling_block, _vanilla_state_properties, vanilla_block_state

_WOODS = ("acacia","bamboo","birch","cherry","crimson","dark_oak","jungle","mangrove",
          "oak","pale_oak","poplar","spruce","warped")
_FENCES = frozenset("minecraft:"+wood+"_fence" for wood in _WOODS)
_DOORS = frozenset("minecraft:"+wood+"_door" for wood in (*_WOODS,"wooden"))
_FENCE_BOUND = ((0.,0.,0.,1.,1.5,1.),)


def _door_geometry(pos, primary, name, context, actors, states, reference_door):
    prop = _vanilla_state_properties(name,primary,hashed=True)
    upper = prop.get("upper_block_bit")
    if upper not in (0,1):
        return None
    x,y,z=pos
    other=(x,y-1 if upper else y+1,z)
    if other in actors:
        return None
    paired = _dry_primary(context.get(other),states)
    neighbor = vanilla_block_state(paired,hashed=True) if paired is not None else None
    if neighbor is None or neighbor.name!=name:
        return None
    opposite = _vanilla_state_properties(name,paired,hashed=True)
    if opposite.get("upper_block_bit")!=1-upper:
        return None
    lower,top=(opposite,prop) if upper else (prop,opposite)
    deps=frozenset((pos,other))
    # Preserve the explicit V3 reference-derived hypothesis, not a BDS
    # catalogue: lower open/facing + upper hinge, one calibrated family.
    if (reference_door and name=="minecraft:spruce_door" and lower.get("open_bit")==1
            and lower.get("minecraft:cardinal_direction")=="south"):
        hinge=top.get("door_hinge_bit")
        if hinge==0:
            return (((0.,0.,0.,1.,1.,3/16),),deps,False)
        if hinge==1:
            return (((0.,0.,13/16,1.,1.,1.),),deps,False)
    # Matched doors of other orientations, or closed, are not traversable.
    return _UNIT,deps,True


def _world(pos,boxes):
    return pos,tuple(tuple(p+v for p,v in zip(pos*2,box,strict=True)) for box in boxes)


def _signed_shapes(rows, actors, context, feet_y, reference_door):
    states=_dry_states()
    shapes,opaque,floors,deps=[],[],set(),{}
    for cell,row in rows.items():
        if not feet_y-1<=cell[1]<=feet_y+2:
            continue
        primary=_dry_primary(row,states)
        state=vanilla_block_state(primary,hashed=True) if primary is not None else None
        if state is None or _is_falling_block(state.name):
            continue
        if state.name in _FENCES:
            # Stock wooden fence arms are contextual. The conservative
            # owner-column bound retains their whole 1.5-block height.
            opaque.append(_world(cell,_FENCE_BOUND))
            continue
        if state.name in _DOORS:
            result=_door_geometry(cell,primary,state.name,context,actors,states,reference_door)
            if result is not None:
                boxes,deps[cell],exterior=result
                (opaque if exterior else shapes).append(_world(cell,boxes))
            continue
        boxes=state.dry_collision_boxes
        if boxes is None and not state.unresolved_overhang:
            boxes=state.collision_boxes
        if not (_contained(boxes) or boxes is None and state.dry_owner_contained):
            continue
        if _full_dry_floor(state,boxes):
            floors.add(cell)
        # A rotated solid shape is not itself a movement eligibility claim.
        # Dry stock open trapdoors initially admit own-cell space; other
        # stock states keep the conservative solid volume unless dry cover.
        if not ((state.name=="minecraft:trapdoor" or state.name.endswith("_trapdoor"))
                and boxes and _vanilla_state_properties(state.name,primary,hashed=True).get("open_bit")==1
                or _dry_body_cover(primary,state,states)):
            boxes=_UNIT
        shapes.append(_world(cell,boxes))
    for cell,(kind,row) in actors.items():
        if feet_y-1<=cell[1]<=feet_y+2:
            result=opaque_actor_bound(cell,row,context,kind=kind)
            if result is not None:
                boxes,deps[cell]=result
                opaque.append(_world(cell,boxes))
    return _FlatClearance(frozenset(floors),tuple(shapes),tuple(opaque)),deps


class _ClearanceSearch(_Search):
    """The existing cardinal frontier; a complete swept tape still has veto."""
    def __init__(self,rows,bounds,check):
        super().__init__(rows,bounds,2048)
        self.check=check

    def stand(self,start,end):
        try:
            _span_clearance(self.check,start,end)
        except NoDryMotion:
            return False
        return True


def compile_signed_clearance(rows, actors, context, start, target, bounds, opening, reverse, ticks, *,
                             reference_door=False):
    clearance,deps=_signed_shapes(rows,actors,context,start[1],reference_door)
    search=_ClearanceSearch(rows,bounds,_sweep_checker(clearance,start[1]))
    ends=frozenset(((target[0],start[1],target[1]),))
    try:
        for route in islice(search.traverse(start,ends,excluded_heading=reverse,vertical=False),2):
            swept=set()
            try:
                frames=_compile_flat_clearance(route,opening.ready,opening.look,clearance,
                                               max_frames=ticks,swept_owners=swept)
            except NoDryMotion:
                continue
            return frames,frozenset(swept.union(*(deps[pos] for pos in swept if pos in deps)))
    except NoDryRoute:
        pass
    return None
