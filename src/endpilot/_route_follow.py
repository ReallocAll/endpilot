"""Park a moving goal only against current search and stance evidence."""

from __future__ import annotations

import math
from contextlib import ExitStack


from ._route_execution import _FollowWait
from .navigation import NavigationResult
from .simulation import _REST_SPEED


async def wait_for_target_contact(owner):
    """Wait only for a previously verified, still-bound actor in flight.

    The outer navigation owns the timeout and cancellation. Do not search,
    steer from a stale point, or retain the old stance across the wait.
    """
    instance = owner.bound_target
    if (owner.budget.deadline is None or owner.budget.remaining <= 0
            or owner.budget.expanded >= owner.world.rules.max_expansions
            or owner.leases.opened_passages or owner.controls.release_sneak
            or owner.controls.release_input or owner.surfaces.horizontal_speed() >= _REST_SPEED):
        return False
    actor = owner.actor
    with ExitStack() as cleanup:
        wake = actor.route_signals.watch_packets(actor.packets, cleanup)
        while True:
            wake.clear()
            owner.check_active()
            actor._require_follow_reader()
            if owner.bound_feet() is not None:
                return True
            if not instance.livestock_airborne_delta or actor._closing:
                return False
            await wake.wait()


def parked_status(owner):
    result = owner.interrupted(check_deadline=False)
    if result is not None:
        return result
    position = owner.actor.input_position
    if position is None or not owner.actor._ray_pose_current or not all(map(math.isfinite, position)):
        return owner.abandon("unknown", "position_changed")
    cell = owner.actor._foot_cell(position)
    on_carpet = owner.world.graph.carpet_walking and owner.world.blocks.terrain.walking_carpet(cell)
    traversal = owner.actor._navigation_traversal_pose(owner.world.graph, cell)
    if traversal or owner.world.graph.tread_kind(cell) is not None:
        footing = owner.surfaces.tread_contact(traversal=traversal)
        if footing is None:
            return owner.abandon("unknown", "stance_unavailable")
        standing = stance = footing is not False
        edge_pose = traversal and owner.actor._navigation_offset_tread(owner.world.graph, cell)
    else:
        stance, edge_pose = owner.actor._navigation_walk_stance(owner.world.graph, cell)
        standing = (
            owner.actor._idle_motion.contact_at(owner.world.blocks, cell[1]) is not None
            or owner.surfaces.path_has_footing(cell[1])
            or owner.surfaces.carpet_has_footing(cell)
            or owner.actor._navigation_start_is_standing(
                owner.world.blocks, cell, owner.world.grass_path_walking, carpet=on_carpet
            )
        )
        if (
            (owner.tracking.follow_wait is not None or owner.goal_spec.pickup is not None)
            and stance is True
            and standing
            and not edge_pose
            and not on_carpet
            and not owner.surfaces.at_center(cell, position[0], position[2])
        ):
            x, eye_y, z = position
            feet = x, eye_y - 1.62, z
            if owner.tracking.follow_wait is not None:
                with owner.world.blocks._track_navigation_terrain(owner.tracking.follow_wait.search.terrain_reads):
                    clear = owner.world.blocks.terrain.level_walk_clearance(feet, feet)
            else:
                clear = owner.world.blocks.terrain.level_walk_clearance(feet, feet)
            if clear is not True:
                return owner.abandon("unknown", "stance_unavailable")
    if (
        not owner.world.graph.in_bounds(cell)
        or not (owner.surfaces.ladder_has_footing(position) or standing)
        or (
            not edge_pose
            and owner.tracking.follow_wait is None
            and owner.goal_spec.pickup is None
            and not owner.surfaces.at_center(cell, position[0], position[2])
        )
        or owner.surfaces.horizontal_speed() >= _REST_SPEED
        or owner.reports.teleport_pending is not None
        or owner.motion.jump.floor is not None
    ):
        reason = "position_changed"
    elif stance is None:
        return owner.abandon("unknown", "stance_unavailable")
    elif not stance:
        reason = "stance_unavailable"
    elif owner.goal_spec.pickup is not None and owner.goal_spec.pickup.anchor() is None:
        # A dry-only pursuit cannot steer to a lower item in water. Keep
        # the bound Take listener for the requested grace period.
        pickup = owner.goal_spec.pickup
        if (pickup.on_parked is not None and not owner.world.rules.allow_swimming
                and not owner.budget.input_frames_handed_off and not owner.expired()
                and pickup.below_in_water()):
            pickup.on_parked()
            return owner.outcome("unknown", reason="pickup_parked")
        return owner.outcome("budget") if owner.expired() else None
    elif (
        owner.world.graph.check_goal(
            owner.planner.resolve_search_goal(owner.cursor.goal), cell, eye=position, edge_pose=edge_pose
        )[0]
        is not True
    ):
        reason = "goal_unmatched"
    else:
        reason = None
    if owner.tracking.follow_wait is not None and reason == "goal_unmatched":
        wait = owner.tracking.follow_wait
        if position == wait.position and still_unmatched(owner, wait, cell, edge_pose):
            return owner.outcome(wait.search.plan.status) if owner.expired() else None
    if owner.goal_spec.pickup is not None and owner.goal_spec.pickup.anchor() is None:
        return owner.abandon("unknown", reason)
    if owner.expired():
        return owner.outcome("reached", cell) if reason is None else owner.outcome("budget")
    if owner.goal_spec.pickup is not None and reason is None:
        return owner.outcome("reached", cell)
    return reason


def still_unmatched(owner, wait, cell, edge_pose):
    search = wait.search
    if not search.terrain_reads.current:
        return False
    current = owner.planner.resolve_search_goal(owner.cursor.goal)
    if current.point == wait.checked_target:
        return True
    window = search.equivalent_window
    if window is None:
        return False
    # Compare against the search sample, never a chain of recent positions.
    with owner.world.blocks._track_navigation_terrain(search.terrain_reads):
        if not owner.planner.same_search_matches(
            search.goal, current, window, cell, wait.position, edge_pose=edge_pose
        ):
            return False
    wait.checked_target = current.point
    return True


async def park_outside(owner, search, cell, *, approached=False):
    before, sequence = owner.actor.input_position, owner.actor._positions.sequence
    if owner.controls.release_input or owner.surfaces.horizontal_speed() >= _REST_SPEED:
        await owner.release_at_arrival(cell)
    if owner.budget.remaining <= 0 or owner.budget.expanded >= owner.world.rules.max_expansions:
        return owner.outcome("budget")
    if (result := owner.interrupted()) is not None:
        return result
    position = owner.actor.input_position
    # A failure from one stance cannot be bound to a different
    # accepted position after a callback or input release. A proved
    # approach may park at its own endpoint, including local neutral
    # coasting there, but not at a changed correction position.
    if position is None or not owner.actor._ray_pose_current:
        return owner.abandon("unknown", "position_changed")
    if (
        owner.actor._foot_cell(position) != cell
        or (not approached and (cell != search.plan.start or position != search.source_position))
        or (
            approached
            and (
                search.approach is None
                or owner.cursor.plan is not search.approach
                or cell != search.approach.endpoint
                or (owner.actor._positions.sequence != sequence and position != before)
            )
        )
    ):
        owner.cursor.aimed_cell = None
        owner.invalidate("position_changed")
        return None
    pickup = owner.goal_spec.pickup
    if (pickup is not None and pickup.on_parked is not None and not approached
            and not owner.budget.input_frames_handed_off
            and search.plan.status in ("unknown", "unreachable") and search.terrain_reads.current):
        anchor, grounded = pickup.supported(pickup.live())
        if grounded is True and anchor is not None and pickup.anchor() == search.goal.point:
            pickup.on_parked()
            return owner.outcome(search.plan.status, reason="pickup_parked")
    owner.tracking.follow_wait = _FollowWait(search, position, search.goal.point)
    owner.cursor.retire()
    owner.tracking.parked = True
    return None

async def resume(owner):
    """Clear the wake signal before checking for changes during release."""
    wake = owner.goal_spec.follow_wake
    wake.clear()
    status = parked_status(owner)
    if status is None:
        await wake.wait()
        return None
    if isinstance(status, NavigationResult):
        return status
    owner.tracking.parked = False
    owner.tracking.follow_wait = None
    owner.cursor.aimed_cell = None
    owner.invalidate(status)
    return None
