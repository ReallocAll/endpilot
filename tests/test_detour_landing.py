"""Keep a verified exit preference across a failed live departure check."""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal
from endpilot._route_edges import RouteEdges
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


class DetourLanding(IsolatedAsyncioTestCase):
    async def test_a_fresh_launch_check_does_not_send_the_walker_back_inside(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Bend", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        actor._navigation_air_supply = lambda: 300
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        air, = _hashes_for_name("minecraft:air", protocol=2259)
        # The inside lane at z=1 looks closer to the goal but ends at
        # a wall. The outside lane returns east after a rise and a turn.
        floor = {(x, 0): 66 for x in range(-4, 1)}
        floor.update({(x, 1): 66 for x in range(-4, 3)})
        floor.update({(x, -3): 66 for x in range(-6, 6)})
        floor.update({(4, z): 66 for z in range(-3, 2)})
        floor.update({(-5, 0): 67, (-6, 0): 68, (-5, -1): 66, (-6, -1): 66, (-6, -2): 66})
        for x in range(-9, 8):
            for z in range(-7, 4):
                for y in range(65, 71):
                    put_block(blocks, (x, y, z, 0), stone if y < floor.get((x, z), 70) else air)
                    put_block(blocks, (x, y, z, 1), air)

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        goal = NearXZGoal((4, 1), 0)
        rules = replace(RULES, search_radius=4, vertical_radius=3, allow_swimming=True,
                        prefer_feasible_ordinary=True, max_expansions=700)
        walks = RouteEdges.walks
        refused = False
        plans = []

        def require_new_departure(edges, source, destination, *, live_departure=False):
            nonlocal refused
            if live_departure and not refused and (source, destination) == ((-5, 67, 0), (-6, 66, -1)):
                refused = True
                return False
            return walks(edges, source, destination, live_departure=live_departure)

        with patch.object(RouteEdges, "walks", require_new_departure):
            result = await bot.navigate(goal, rules=rules, ticks=165, timeout=30, on_plan=plans.append)
        self.assertTrue(refused)
        self.assertTrue(result.arrived, result)
        self.assertFalse(result.input_release_unconfirmed)
        self.assertTrue(any(p.start == (-5, 67, 0) and p.expanded for p in plans))
        self.assertNotIn((0, 66, 1), [p.endpoint for p in plans])
