"""A private bounded executor for a short, checked dry route."""
import asyncio
from contextlib import nullcontext
from dataclasses import replace
import math
from typing import NamedTuple

from ._ordinary_motion_state import _OrdinaryMotion, _PoseEvidence
from .client_clock import TICK_PERIOD_NS, _next_input_slot, _skip_expired_input_slots
from .simulation import PlayerSimulationControls, _POSE_TOLERANCE, _REST_SPEED, _capture_terrain, _horizontal_delta, _manual_acceleration, _ordinary_coast, simulate_player_step


def _stamp(motion, blocks):
    return (motion._dimension_epoch, motion._pose_generation, motion._ordinary_prediction_pose(),
            blocks.dimension_id, motion._rotation, motion._dry_motion_mode_revision)


class _ParkedPrediction(NamedTuple):
    """Single-use continuity across an immediately adjoining action; never a raw position."""
    owner: _OrdinaryMotion
    observed: object
    world: object
    epoch: tuple
    reads: object
    next_tick: int

    def matches(self, motion, blocks):
        state = self.owner.prediction
        if state is None or not state.on_ground or state.velocity != (0., 0., 0.):
            return False
        x, y, z = state.feet_position
        return (blocks is self.world and motion.position_observation is self.observed
                and self.epoch == _stamp(motion, blocks) and self.epoch[2] is not None
                and not blocks._closed and blocks._navigation_terrain_current(self.reads)
                and motion._input_position == (x, y + 1.62, z) and motion._velocity == state.velocity
                and motion._observed_ground is True and motion._simulation_controls_quiet()
                and motion._standard_ground_motion(blocks))

    def after_release(self, motion, blocks):
        # The common arrival path returned from both neutral sends, then
        # rechecked stance/goal. No movement or new observation may intervene.
        if motion._tick == self.next_tick + 2 and self.matches(motion, blocks):
            motion._experimental_dry_parked = self._replace(next_tick=motion._tick)


class _Execution(NamedTuple):
    status: str
    directional_frames: int = 0
    parked: _ParkedPrediction | None = None


class _StaleInput(Exception):
    pass


async def _execute_dry_chain(motion, blocks, nodes, *, ticks, timeout, action=None,
                             on_possible=None, on_accepted=None, on_uncertain=None):
    if not 2 <= len(nodes) <= 6:
        return _Execution("not_admitted")
    steps = [(b[0] - a[0], b[2] - a[2]) for a, b in zip(nodes, nodes[1:])]
    if any(b[1] != nodes[0][1] for b in nodes) or any(abs(x) + abs(z) != 1 for x, z in steps):
        return _Execution("not_admitted")
    turns = [i for i in range(1, len(steps)) if steps[i] != steps[i - 1]]
    if len(turns) > 1 or (turns and steps[0] == (-steps[-1][0], -steps[-1][1])):
        return _Execution("not_admitted")
    start = motion.position_observation
    initial = motion._tick
    reads = blocks._new_navigation_terrain_reads(sticky_implicit_air=True)
    parked = getattr(motion, "_experimental_dry_parked", None)
    if parked is not None:
        motion._experimental_dry_parked = None
    if (action is not None and parked is not None and initial == parked.next_tick
            and parked.matches(motion, blocks)):
        owner = parked.owner
        seed = owner.prediction
    else:
        with blocks._track_navigation_terrain(reads):
            seed = motion._capture_simulation_state(blocks, (.6, 1.8), _navigation_owner=action)
        if start is None or seed is None or motion._observed_ground is not True:
            return _Execution("not_admitted")
        x, y, z = start.position
        evidence = _PoseEvidence((x, y - 1.62, z), None, True, None)
        owner = _OrdinaryMotion(evidence, seed, history_size=16)
    x, y, z = seed.feet_position
    seed_eye = x, y + 1.62, z
    initial_eye = motion._input_position
    axes = (nodes[-1][0] + .5, y, nodes[-1][2] + .5)
    pivot = (nodes[turns[0]][0] + .5, y, nodes[turns[0]][2] + .5) if turns else None
    waypoint = pivot or axes
    if motion._foot_cell(seed_eye) != nodes[0] or seed.velocity != (0., 0., 0.):
        return _Execution("not_admitted")
    with blocks._track_navigation_terrain(reads):
        if (blocks._level_walk_clearance(seed.feet_position, waypoint) is not True
                or (pivot and blocks._level_walk_clearance(pivot, axes) is not True)):
            return _Execution("not_admitted")
    epoch = _stamp(motion, blocks)
    tolerance = .08
    stalled = False
    yaw = math.radians(seed.yaw)
    edge_x, edge_z = nodes[1][0] - nodes[0][0], nodes[1][2] - nodes[0][2]
    toward_strafe = edge_x * math.cos(yaw) + edge_z * math.sin(yaw)
    toward_forward = edge_z * math.cos(yaw) - edge_x * math.sin(yaw)
    def goal_distance(feet):
        return math.hypot(feet[0] - axes[0], feet[2] - axes[2])

    binding = motion.packets.protocol.binding
    def current():
        return (_stamp(motion, blocks) == epoch and not blocks._closed
                and blocks._navigation_terrain_current(reads)
                and motion._can_send_input and not motion._closing
                and not motion._changing_dimension and not motion._stop_requested
                and motion._teleport_pending is None and motion._unconfirmed_ground_release_tick is None
                and not motion._held_controls and not any(motion._manual_vector or ())
                and motion._move_target is None and motion._look_submission is None
                and motion._actor_flag(binding.ActorFlags.SPRINTING) is False
                and motion._standard_ground_motion(blocks))
    observed = start
    previous_receipt = None
    def received(raw):
        nonlocal stalled, observed, previous_receipt
        if not current():
            owner.invalidate_prediction()
        elif (latest := motion.position_observation) is not observed:
            # Movement's earlier subscriber has already accepted or rejected
            # this packet. Do not reconcile a duplicate, a future body, or
            # another actor's raw report simply because it decoded.
            observed = latest
            grounding = motion._server_grounding
            if (raw.packet_id == binding.CorrectPlayerMovePredictionPacket.ID and latest is not None
                    and latest.source == "CorrectPlayerMovePrediction" and grounding is not None
                    and grounding[2] is latest.position and grounding[0] == motion._last_correction_tick
                    and grounding[0] >= max(1, initial)):
                tick, grounded, (x, y, z), velocity = grounding
                receipt = _PoseEvidence((x, y - 1.62, z), velocity, grounded, tick)
                previous = previous_receipt
                previous_receipt = receipt
                # Preserve the accepted interval before reconciliation trims it.
                controls = (() if previous is None else
                            owner.committed_controls(previous.input_tick, receipt.input_tick))
                corrected = owner.correct(receipt)
                if pivot:
                    # A real correction establishes a pose, not which leg is still certified.
                    owner.invalidate_prediction()
                elif (corrected == "predicted" and previous is not None
                        and previous.grounded is True and receipt.input_tick > previous.input_tick
                        and goal_distance(receipt.feet) >= goal_distance(previous.feet) - _POSE_TOLERANCE
                        and any(c.strafe * toward_strafe + c.forward * toward_forward > 0 for c in controls)):
                    # Position did not improve across two actual server receipts.
                    # Predicted displacement and silence are not evidence here.
                    stalled = True
            else:
                owner.invalidate_prediction()

    loop = asyncio.get_running_loop()
    budget = asyncio.timeout(timeout)
    async with (motion._action_lock if action is None else nullcontext()):
        if (motion.position_observation is not start or motion._tick != initial
                or motion._active_done is not action or motion._input_position is not initial_eye):
            return _Execution("not_admitted")
        if action is None:
            motion._stop_requested = False
        if not current():
            return _Execution("not_admitted")
        if action is None:
            done = motion._active_done = asyncio.Event()
        unsubscribe = motion.packets.subscribe_raw(received)
        frames = 0
        release = False
        now_ns = lambda: round(loop.time() * 1e9)
        due = now_ns() + TICK_PERIOD_NS
        try:
            async with budget:
                for frame in range(ticks + 1):
                    if frame < ticks:
                        while True:
                            now = now_ns()
                            due = _skip_expired_input_slots(due, now)
                            if now >= due:
                                break
                            await asyncio.sleep((due - now) / 1e9)
                    if motion._stop_requested:
                        return _Execution("stopped", frames)
                    if stalled:
                        return _Execution("stalled", frames)
                    state = owner.prediction
                    if state is None or not current():
                        return _Execution("unknown", frames)
                    x, _, z = state.feet_position
                    if pivot and waypoint == pivot and math.hypot(pivot[0] - x, pivot[2] - z) <= .2:
                        waypoint = axes
                        edge_x, edge_z = steps[-1]
                    dx, dz = waypoint[0] - x, waypoint[2] - z
                    vx, _, vz = state.velocity
                    if waypoint == axes and math.hypot(dx, dz) <= tolerance and max(abs(vx), abs(vz)) < _REST_SPEED:
                        # No recent receipt proved external arrival. Never return reached.
                        parked = _ParkedPrediction(owner, observed, blocks, epoch, reads, motion._tick)
                        return _Execution("predicted_settled", frames, parked if action is not None else None)
                    if frame == ticks:
                        return _Execution("budget", frames)
                    ax, az = 4 * dx - 8 * vx, 4 * dz - 8 * vz
                    yaw = math.radians(state.yaw)
                    with blocks._track_navigation_terrain(reads):
                        terrain = _capture_terrain(blocks, state.feet_position, (.6, 1.8), ordinary=True)
                    basis = replace(state, _terrain=terrain)
                    proposal = None
                    for authority in (1., .50):
                        scale = authority / max(authority, math.hypot(ax, az))
                        controls = PlayerSimulationControls(
                            strafe=scale * (ax * math.cos(yaw) + az * math.sin(yaw)),
                            forward=scale * (az * math.cos(yaw) - ax * math.sin(yaw)))
                        def admissible(origin):
                            preview = simulate_player_step(origin, controls)
                            if preview is None or not preview.on_ground:
                                return False
                            coast = _ordinary_coast(preview, y)
                            if not isinstance(coast, tuple):
                                return False
                            path = (preview, *(frame for _, frame in coast))
                            if authority == 1. and any(
                                (p.feet_position[0] - waypoint[0]) * edge_x +
                                (p.feet_position[2] - waypoint[2]) * edge_z > tolerance for p in path
                            ):
                                return False
                            if not pivot:
                                return True
                            with blocks._track_navigation_terrain(reads):
                                return all(blocks._level_walk_clearance(a.feet_position, b.feet_position) is True
                                           for a, b in zip((origin, *path), path))

                        if not admissible(basis):
                            continue
                        if pivot:
                            # Check corner clearance under the small additional ordinary
                            # acceleration as well. Never commit this alternate pose.
                            qx, qz = _horizontal_delta(controls.strafe, controls.forward, yaw,
                                                       _manual_acceleration(.03, True, False), 1.)
                            if not admissible(replace(basis, velocity=(vx + qx, basis.velocity[1], vz + qz))):
                                continue
                        proposal = owner.prepare(motion._tick, controls, terrain=terrain)
                        break
                    if proposal is None:
                        return _Execution("unknown", frames)
                    moving = bool(controls.strafe or controls.forward)
                    writing = False
                    def guard(tick):
                        nonlocal writing, release
                        if stalled or tick != proposal.tick or not current() or owner.prediction is not state:
                            raise _StaleInput()
                        if on_possible is not None:
                            on_possible(tick)
                        writing = True
                        release |= moving
                    try:
                        tick = await motion._send_input(
                            False, move_vector=(controls.strafe, controls.forward),
                            ordinary_step=proposal.predicted, on_transport_send=guard)
                    except _StaleInput:
                        return _Execution("stopped" if motion._stop_requested else "stalled" if stalled else "unknown", frames)
                    except (Exception, asyncio.CancelledError):
                        owner.abort(proposal, delivery_uncertain=writing)
                        if writing and on_uncertain is not None:
                            on_uncertain(proposal.tick)
                        raise
                    frames += moving
                    if on_accepted is not None:
                        on_accepted(controls)
                    if motion._stop_requested:
                        return _Execution("stopped", frames)
                    if stalled:
                        return _Execution("stalled", frames)
                    if tick != proposal.tick or not current() or not owner.commit(proposal):
                        return _Execution("unknown", frames)
                    due = _next_input_slot(due, now_ns())
                return _Execution("budget", frames)
        except TimeoutError:
            if not budget.expired():
                raise
            return _Execution("budget", frames)
        finally:
            unsubscribe()
            try:
                if (action is None and release and motion._pose_generation == epoch[1]
                        and motion._teleport_pending is None and not motion._closing):
                    async with asyncio.timeout(.25):
                        await motion._release_input(_expected_epoch=epoch[0])
            finally:
                if action is None:
                    motion._active_done = None
                    done.set()
