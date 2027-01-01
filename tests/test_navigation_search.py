"""Double jumps must keep both the first flight and the final landing verifiable."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase

from endpilot import Client, FootGoal
from endpilot._parkour_search import ParkourSearch
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class ParkourSearchEvidence(IsolatedAsyncioTestCase):
    def setUp(self):
        actor, self.blocks = RegionNativeModel().fixture()
        actor._navigation_hunger = lambda: 20
        self.bot = Client("Runner", protocol=2259)
        self.bot._live.movement, self.bot._live.blocks = actor, self.blocks
        self.air, = _hashes_for_name("minecraft:air", protocol=2259)
        self.stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        # One intermediate pad and two possible second landings.
        for x in range(-8, 12):
            for z in range(-8, 9):
                if z or x not in (0, 1, 2, 5, 9, 10):
                    put_block(self.blocks, (x, 65, z, 0), self.air)

    async def test_sliced_preview_keeps_a_near_miss_and_rejects_a_low_ceiling(self):
        rules = replace(RULES, search_radius=11, allow_parkour=True, allow_sprinting=True)
        goal = FootGoal((10, 66, 0))
        put_block(self.blocks, (3, 69, 1, 0), self.stone)
        initial = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual(initial.status, "found")
        self.assertEqual(initial.endpoint, goal.position)
        self.assertEqual(await self.bot.plan_navigation_async(goal, rules=rules), initial)
        put_block(self.blocks, (3, 69, 0, 0), self.stone)
        blocked = await self.bot.plan_navigation_async(goal, rules=rules)
        self.assertEqual(blocked.status, "unreachable")

    def test_different_landings_keep_independent_first_flight_evidence(self):
        search = ParkourSearch(self.blocks)
        source = (1, 66, 0)
        first, second = (9, 66, 0), (10, 66, 0)

        def chains(goal):
            return search.find(self.blocks, source, lambda cell: abs(cell[0]) <= 11 and abs(cell[2]) <= 8,
                               None, True, goal, origin=(0, 66, 0))

        a, b = self.blocks.terrain_proof(), self.blocks.terrain_proof()
        with self.blocks._track_navigation_terrain(a):
            self.assertIn(first, chains(first))
            self.assertIn(second, chains(second))
        with self.blocks._track_navigation_terrain(b):
            self.assertIn(second, chains(second))
        # The new ceiling blocks the first jump, away from either landing.
        put_block(self.blocks, (3, 69, 0, 0), self.stone)
        self.assertFalse(a.current)
        self.assertFalse(b.current)
        self.assertFalse(chains(first))
        put_block(self.blocks, (3, 69, 0, 0), self.air)
        self.assertIn(first, chains(first))
