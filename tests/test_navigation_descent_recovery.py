"""Deterministic client replay of the recorded #1 approach crop."""
from pathlib import Path
import unittest

from endpilot import FootGoal, NavigationRules
import test_navigation


def _load_terrain():
    palette = {}
    rows = []
    path = Path(__file__).with_name("fixtures") / "navigation_descent_recovery.txt"
    for line in path.read_text(encoding="ascii").splitlines():
        if not line or line.startswith("#"):
            continue
        if " " in line:
            key, block_id, _ = line.split()
            palette[key] = int(block_id, 16)
        else:
            rows.append(line)
    for index, row in enumerate(rows):
        y, z = divmod(index, 8)
        for x, key in enumerate(row):
            yield (x - 9, y + 68, z - 4), palette[key]


class DescentRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_route_continues_only_after_fresh_grounded_descent(self):
        for grounding in (False, True):
            with self.subTest(grounding=grounding):
                await self._check_descent(grounding)

    async def test_unrelated_rejection_does_not_replace_stale_deferral(self):
        await self._check_descent(True, stale_deferral=True)

    async def _check_descent(self, grounding, *, stale_deferral=False):
        h = test_navigation.BlockApproachTests()
        await h.asyncSetUp()
        try:
            h.blocks._player_game_type = "SURVIVAL"
            h.movement._gap_jump_allowed = lambda: True
            for position, block_id in _load_terrain():
                h.set_block(position, block_id)
                h.set_block(position, h.AIR, layer=1)
            binding = h.binding
            h.movement._on_packet(h.stream.protocol.encode(binding.RespawnPacket(
                pos=binding.Vec3(x=.5, y=72.62, z=.5),
                state=binding.PlayerRespawnState.READY_TO_SPAWN, runtime_id=1,
            )))

            neutral_near_landing = 0
            reported = False

            def observe():
                nonlocal neutral_near_landing, reported
                frame = h.stream.sent[-1]
                if (frame.move.x or frame.move.y or not -4.25 < frame.pos.x < -3.35
                        or not 1.1 < frame.pos.z < 1.9):
                    return
                neutral_near_landing += 1
                if grounding and not reported and neutral_near_landing >= 3:
                    reported = True
                    h.correct_position(frame.pos.x, 71.62, frame.pos.z,
                                       on_ground=True, tick=frame.client_tick)

            h.stream.on_send = observe
            goal = FootGoal((-6, 70, -3))
            rules = NavigationRules(search_radius=14, vertical_radius=5, max_expansions=2200,
                                    allow_sprinting=False, allow_swimming=False, allow_parkour=False,
                                    max_digs=0, max_placements=0)
            events = []
            changed = False

            def capture(event):
                nonlocal changed
                events.append(event)
                if (stale_deferral and not changed and event.kind == "plan" and event.adopted
                        and ((-3, 71, 1), (-4, 70, 1)) in zip(event.plan.nodes, event.plan.nodes[1:])):
                    # This upper corner belongs to the consulted diagonal rejection's
                    # watch volume, but not the other rejection or the lower landing.
                    position = (-2, 73, 2)
                    self.assertEqual(h.blocks.observed_block(position).runtime_id, h.AIR)
                    h.set_block(position, h.STONE)
                    changed = True

            with h.time_navigation():
                result = await h.bot.navigate(goal, rules=rules, ticks=220, timeout=18, on_event=capture)
            if stale_deferral:
                self.assertTrue(changed)
                self.assertFalse(any(event.kind == "transition_completed" for event in events))
                self.assertNotEqual(result.status, "reached")
                return
            self.assertGreaterEqual(neutral_near_landing, 3)
            self.assertIs(reported, grounding)
            transitions = [event for event in events if event.kind == "transition_completed"]
            self.assertEqual(len(transitions), int(grounding))
            if grounding:
                self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
            else:
                self.assertIn(result.status, ("unknown", "budget"))
                self.assertIsNone(result.stand_position)
                self.assertIsNone(h.bot.movement_state.on_ground)
                # With no receipt, only the lower-edge approach may move, not the suffix.
                self.assertTrue(all(frame.pos.x > -3.5 for frame in h.stream.sent
                                    if frame.pos.z > 1.1 and (frame.move.x or frame.move.y)))
        finally:
            await h.asyncTearDown()
