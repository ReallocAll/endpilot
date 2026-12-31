"""Retain one adopted dry gap route for equivalent cell goals."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import BoxGoal, Client, FootGoal, NearXZGoal, XZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RegionNativeModel, RULES, put_block


class OrdinaryGapSuffix(IsolatedAsyncioTestCase):
    def test_sprint_gap_respects_permission_hunger_and_runout(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("SprintGap", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        for x in (3, 4, 5):
            put_block(blocks, (x, 65, 0, 0), air)
        rules = replace(RULES, allow_parkour=True, allow_sprinting=True)
        source, landing = (0, 66, 0), (6, 66, 0)

        def path(policy=rules):
            return bot.plan_navigation(FootGoal(landing), rules=policy).nodes

        actor._navigation_hunger = lambda: 20
        self.assertEqual(path(), (source, landing))
        self.assertNotEqual(path(replace(rules, allow_sprinting=False)), (source, landing))
        self.assertNotEqual(path(replace(rules, allow_parkour=False)), (source, landing))
        actor._navigation_hunger = lambda: 6
        self.assertNotEqual(path(), (source, landing))
        actor._navigation_hunger = lambda: 20
        put_block(blocks, (7, 65, 0, 0), air)
        self.assertNotEqual(path(), (source, landing))

    @staticmethod
    def fixture():
        actor, blocks = RegionNativeModel().fixture()
        bot = Client("GapSuffix", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # A dirt takeoff uses the ordinary gap driver instead of the stone-only driver.
        put_block(blocks, (0, 65, 0, 0), dirt)
        put_block(blocks, (1, 65, 0, 0), air)
        for x in range(-8, 10):
            for z in (-1, 1):
                for y in range(66, 70):
                    put_block(blocks, (x, y, z, 0), stone)
        return actor, bot

    async def trial(self, goal, *, correct=False):
        actor, bot = self.fixture()
        protocol = bot.protocol
        binding = protocol.binding
        frames, plans, transitions, invalidations = [], [], [], []

        def report(position):
            actor._on_packet(protocol.encode(binding.MovePlayerPacket(
                player_id=1, pos=binding.Vec3(x=position[0], y=position[1], z=position[2]),
                rot=binding.Vec2(x=0, y=0), on_ground=True, reset_position=0,
            )))

        report((.5, 67.62, .5))

        async def send(packet, before_send=None):
            before_send()
            frames.append(packet)

        def event(record):
            if record.kind == "transition_completed":
                transitions.append((record.plan, len(frames)))
                if correct and len(transitions) == 1:
                    report(actor.input_position)
            elif record.kind == "invalidated":
                invalidations.append((record.reason, len(frames)))

        with patch.object(actor, "_send_typed_input", side_effect=send):
            result = await bot.navigate(goal, rules=RULES, ticks=120, timeout=8,
                                        on_plan=plans.append, on_event=event)
        return result, plans, transitions, invalidations

    async def test_supported_gap_retains_the_same_adopted_route(self):
        end = (4, 66, 0)
        for goal in (FootGoal(end), BoxGoal(end, end), XZGoal((4, 0)), NearXZGoal((4, 0), 0)):
            with self.subTest(goal=goal):
                result, plans, transitions, invalidations = await self.trial(goal)
                self.assertTrue(result.arrived, result)
                self.assertEqual(result.stand_position, end)
                plan, = plans
                self.assertEqual(plan.nodes, ((0, 66, 0), (2, 66, 0), (3, 66, 0), end))
                completed, = transitions
                self.assertIs(completed[0], plan)
                self.assertEqual(invalidations, [])

    async def test_new_report_at_the_landing_rejects_the_old_suffix(self):
        goal = BoxGoal((4, 66, 0), (4, 66, 0))
        result, plans, transitions, invalidations = await self.trial(goal, correct=True)
        self.assertTrue(result.arrived, result)
        self.assertEqual(len(plans), 2)
        self.assertEqual(invalidations, [("position_changed", transitions[0][1])])
        self.assertEqual(plans[1].start, (2, 66, 0))
