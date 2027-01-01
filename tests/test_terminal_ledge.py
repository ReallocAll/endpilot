"""A single irreversible drop can end a partial route in a closed pocket."""

from dataclasses import replace
from unittest import TestCase

from endpilot import Client, FootGoal, NearXZGoal
from endpilot.block_data import _hashes_for_name
from native_ground import RULES, RegionNativeModel, put_block


WINDOW = replace(RULES, search_radius=4, vertical_radius=3, max_expansions=128,
                 prefer_feasible_ordinary=True)
LANDING = (4, 64, 1)
DISTANT = NearXZGoal((11, 1), 0)


def turn_at_ledge(*, end=5):
    actor, blocks = RegionNativeModel().fixture()
    bot = Client("Turn", protocol=2259)
    bot._live.movement, bot._live.blocks = actor, blocks
    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
    air, = _hashes_for_name("minecraft:air", protocol=2259)
    # Turn south on the eastern boundary. The drop has a clear braking
    # lane and an eastward step beyond the window in both variants.
    for x in range(-3, 11):
        for z in range(-3, 6):
            if z == 0 and 0 <= x <= 4:
                floor = 66
            elif x == 4 and 1 <= z <= 3 or z == 1 and 5 <= x <= end:
                floor = 64
            else:
                floor = 71
            for y in range(63, 71):
                put_block(blocks, (x, y, z, 0), stone if y < floor else air)
                if y == 63:
                    put_block(blocks, (x, y, z, 1), air)
    return bot


class TerminalLedge(TestCase):
    def test_decline_a_dead_end_but_keep_an_outlet_and_a_nearby_goal(self):
        bot = turn_at_ledge()
        trapped = bot.plan_navigation(DISTANT, rules=WINDOW)
        self.assertEqual((trapped.status, trapped.nodes), ("unknown", ()))
        outlet = turn_at_ledge(end=10).plan_navigation(DISTANT, rules=WINDOW)
        self.assertEqual((outlet.status, outlet.endpoint), ("partial", LANDING))
        near = bot.plan_navigation(FootGoal((5, 64, 1)), rules=WINDOW)
        self.assertEqual((near.status, near.nodes, near.cost), ("partial", outlet.nodes, outlet.cost))
        self.assertEqual(bot.plan_navigation(FootGoal(LANDING), rules=WINDOW).status, "found")

    def test_an_incomplete_probe_keeps_the_verified_exit_and_charges_its_work(self):
        bot = turn_at_ledge()
        # Leave room for part, but not all, of the four-cell pocket.
        short = bot.plan_navigation(DISTANT, rules=replace(WINDOW, max_expansions=40))
        self.assertEqual((short.status, short.endpoint), ("partial", LANDING))
        complete = bot.plan_navigation(DISTANT, rules=WINDOW)
        self.assertEqual(complete.expanded - short.expanded, 2)
