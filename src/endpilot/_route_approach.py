"""Validate a walked approach before ladder, water, slab and gap transitions."""

from __future__ import annotations

from itertools import pairwise


from ._route_motion import _walking_footprint
from .navigation import FootGoal
from ._navigation_goals import _is_gap_jump


def verified_prefix(owner, source, observed, *, mixed_surfaces=False, carried=None):
    origin, prefix = carried if carried is not None else (owner.travel.flat_walk_origin, ())
    if (
        observed is None
        or origin is None
        or owner.reports.teleport_pending is not None
        or source not in owner.cursor.plan.nodes
        or (prefix and prefix[-1] != owner.cursor.plan.nodes[0])
        or (not prefix and source == owner.cursor.plan.nodes[0])
    ):
        return ()
    start_tick, generation, start_position = origin
    if owner.reports.pose_generation != generation:
        return ()
    # Flat walking may leave the last observed pose at the start, or
    # receive a newer ground correction within the verified approach.
    approach = prefix[:-1] + owner.cursor.plan.nodes[: owner.cursor.plan.nodes.index(source) + 1]
    ground = owner.reports.server_grounding
    confirmed = (
        ground is not None
        and ground[1]
        and observed is ground[2]
        and owner.reports.ground_correction_tick == ground[0] >= start_tick
        and _walking_footprint(source[1], observed[0], observed[2]).issubset(approach)
    )
    if observed is not start_position and not confirmed:
        return ()
    legs = tuple(zip(approach, approach[1:]))
    if not all(a[1] == b[1] and abs(a[0] - b[0]) + abs(a[2] - b[2]) == 1 for a, b in legs):
        return ()
    if mixed_surfaces:
        return approach if all(owner.edges.walks(a, b) is True for a, b in legs) else ()
    return approach if all(map(owner.world.blocks.terrain.cruise_stance, approach)) else ()

def can_start(owner, cell):
    if owner.world.blocks.terrain.cruise_stance(cell) and owner.actor._at_standing_height(cell[1], tolerance=0.001):
        return True
    if not owner.world.graph.allow_lower_slab_lane :
        return False
    carpet = owner.world.graph.carpet_walking and owner.world.blocks.terrain.walking_carpet(cell)
    return (
        carpet or owner.world.blocks.terrain.dry_grass_path_stance(cell) is True
    ) and owner.actor._navigation_start_is_standing(
        owner.world.blocks, cell, owner.world.grass_path_walking, carpet=carpet
    )

def prepare_gap(owner, prefix, current, x, z, *, start_eye):
    """Attach a gap launch only to the checked support and pose of this approach."""
    owner.launch.begin_approach()
    if (
        owner.travel.flat_walk_origin is not None
        and owner.travel.walk_origin is not None
        and not any(owner.motion.velocity)
    ):
        gap_source = next((a for a, b in pairwise(prefix) if _is_gap_jump(a, b)), None)
        if gap_source is not None and verified_prefix(owner,gap_source, owner.travel.walk_origin):
            owner.launch.gap_walk_origin = owner.surfaces.gap_prediction_stamp()
    elif (
        start_eye is None
        and isinstance(owner.cursor.goal, FootGoal)
        and owner.unassisted_route and owner.cursor.plan.status == "found"
        and not owner.travel.rolling

        and not owner.launch.parkour_ground_cells
        and owner.travel.ladder_deck is None
        and owner.travel.water_footing is None
        and owner.actor.position_observation is not None
        and owner.actor.position_observation.position is owner.actor.position
        and owner.actor.position == owner.actor.input_position
        and owner.reports.observed_ground is True
        and owner.motion.jump.floor is None
        and not owner.motion.jump_was_pressed
        and not (owner.actor._sprint_key or owner.actor._sprinting or owner.actor._sneaking)
        and not any(owner.motion.velocity)
        and owner.motion.pending_landing is None
        and owner.motion.fall_velocity is None
        and owner.motion.unconfirmed_ground_release_tick is None
        and owner.reports.teleport_pending is None
        and can_start(owner,current)
        and all(map(owner.world.blocks.terrain.cruise_stance, _walking_footprint(current[1], x, z)))
    ):
        gap_source = next((a for a, b in pairwise(prefix) if _is_gap_jump(a, b)), None)
        offcenter = (owner.actor._tick, owner.reports.pose_generation, owner.actor.position), ()
        checked = (
            verified_prefix(owner,gap_source, owner.actor.position, carried=offcenter)
            if gap_source is not None
            else ()
        )
        if len(checked) >= 2:
            heading = tuple(b - a for a, b in zip(checked[0], checked[1], strict=True))
            tail = tuple(a - b for a, b in zip(current, heading, strict=True))
            footprint = _walking_footprint(current[1], x, z)
            straight = all(
                tuple(b - a for a, b in zip(left, right, strict=True)) == heading
                for left, right in pairwise(checked)
            )
            centered_x = x - current[0] - 0.5
            centered_z = z - current[2] - 0.5
            longitudinal = centered_x * heading[0] + centered_z * heading[2]
            lateral = centered_x * heading[2] - centered_z * heading[0]
            # A slight lateral bias can miss the ordinary center check
            # while the entire dry starting footprint stays in one lane.
            centered_lane = footprint == {current} and -0.125 <= longitudinal <= 0 and abs(lateral) <= 0.1 + 1e-6
            side_pose = owner.actor.input_position
            sx = side_pose[0] - current[0] - 0.5
            sz = side_pose[2] - current[2] - 0.5
            side_longitudinal = sx * heading[0] + sz * heading[2]
            side_lateral = sx * heading[2] - sz * heading[0]
            offset = -1 if side_lateral < 0 else 1
            perpendicular = (offset * heading[2], 0, -offset * heading[0])
            side = tuple(tuple(a + b for a, b in zip(cell, perpendicular, strict=True)) for cell in (tail, current))
            side_footprint = _walking_footprint(current[1], side_pose[0], side_pose[2])
            rooted_side = (
                owner.actor._foot_cell(side_pose) == current
                and -0.5 <= side_longitudinal <= -0.3
                and 0.28 <= abs(side_lateral) <= 0.35
                and side_footprint == {tail, current, *side}
                and all(
                    owner.world.graph.in_bounds(cell) and owner.world.blocks.terrain.cruise_stance(cell)
                    for cell in (tail, current, *side)
                )
            )
            ahead = tuple(a + b for a, b in zip(current, heading, strict=True))
            front_root = (
                owner.actor._foot_cell(side_pose) == current
                and checked[:2] == (current, ahead)
                and 0.3 <= side_longitudinal < 0.5
            )
            rooted_front = (
                front_root
                and abs(side_lateral) <= 0.1 + 1e-6
                and side_footprint == {current, ahead}
                and all(map(owner.world.blocks.terrain.cruise_stance, (current, ahead)))
            )
            front_side = tuple(
                tuple(a + b for a, b in zip(cell, perpendicular, strict=True)) for cell in (current, ahead)
            )
            rooted_front_side = (
                front_root
                and 0.28 <= abs(side_lateral) <= 0.35
                and side_footprint == {current, ahead, *front_side}
                and all(
                    owner.world.graph.in_bounds(cell) and owner.world.blocks.terrain.cruise_stance(cell)
                    for cell in (current, ahead, *front_side)
                )
            )
            if (
                straight
                and (
                    footprint == {tail, current}
                    or centered_lane
                    or rooted_side
                    or rooted_front
                    or rooted_front_side
                )
                and owner.world.graph.in_bounds(tail)
            ):
                landing = prefix[prefix.index(gap_source) + 1]
                gap_middle = tuple((a + b) // 2 for a, b in zip(gap_source, landing, strict=True))
                reads = owner.world.blocks.terrain_proof()
                with owner.world.blocks._track_navigation_terrain(reads):
                    extra_support = side if rooted_side else front_side if rooted_front_side else ()
                    for px, py, pz in (tail, *checked, gap_middle, landing, *extra_support):
                        for cy in range(py - 1, py + 4):
                            for layer in (0, 1):
                                owner.world.blocks.observed_block((px, cy, pz), layer=layer)
                owner.launch.gap_walk_origin = owner.surfaces.gap_prediction_stamp()
                if owner.launch.gap_walk_origin is not None:
                    owner.launch.gap_offcenter_origin = offcenter
                    owner.launch.gap_entry_tail = (
                        tail,
                        current,
                        heading,
                        owner.cursor.plan,
                        (gap_source, landing),
                        side_pose
                        if rooted_side or rooted_front or rooted_front_side
                        else owner.actor.input_position,
                        reads,
                    )
                    if rooted_front_side:
                        owner.launch.gap_side_corridor = (current, ahead, *front_side)
                        owner.launch.gap_recenter_ahead = ahead
                    elif rooted_front:
                        owner.launch.gap_side_corridor = (current, ahead)
                        owner.launch.gap_recenter_leading = True
                    elif rooted_side:
                        owner.launch.gap_side_corridor = (tail, current, *side)
