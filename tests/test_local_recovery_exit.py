"""A verified exit may interrupt ordinary search without consuming the dry fallback."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Client, NearXZGoal
from endpilot._navigation_search import StandingSearch
from native_ground import RULES, RegionNativeModel


class LocalRecoveryExit(IsolatedAsyncioTestCase):
    async def travel(self, *, wait_for_exit, limit):
        actor, blocks = RegionNativeModel().fixture()
        actor._navigation_air_supply = lambda: 300
        bot = Client("Walker", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks

        async def send(packet, before_send=None):
            if before_send:
                before_send()

        actor._send_typed_input = send
        loop = asyncio.get_running_loop()
        now, offset = loop.time, 0
        pause = StandingSearch.pause

        def delay(search):
            nonlocal offset
            progress = search.window.detour_progress
            if (not offset and search.expanded >= 3 and not search.window.detour
                    and (not wait_for_exit or progress and progress.active)):
                offset = 3.
                yield search.expanded
            yield from pause(search)

        def skip_proposal(search):
            # Exercise the confirmed pass without shortcutting on flat ground.
            yield from ()

        rules = replace(RULES, search_radius=3, allow_swimming=True, allow_parkour=False,
                        prefer_feasible_ordinary=True, max_expansions=limit)
        events, plans = [], []
        goal = NearXZGoal((7, 0), 0)
        with (patch.object(loop, "time", lambda: now() + offset),
              patch.object(StandingSearch, "pause", delay),
              patch.object(StandingSearch, "feasible_axial_window", skip_proposal),
              patch.object(StandingSearch, "feasible_ordinary", skip_proposal)):
            result = await bot.navigate(goal, rules=rules, ticks=200, timeout=15,
                                        on_event=events.append, on_plan=plans.append)
        self.assertEqual(offset, 3.)
        self.assertEqual([e.goal for e in events if e.kind == "recovery"], [goal])
        self.assertEqual(result.status, "reached")
        self.assertEqual(plans[0].status, "partial")
        self.assertEqual(plans[0].endpoint, (3, 66, 0))
        if not wait_for_exit:
            self.assertLessEqual(result.expanded, 12)
        return plans[0].expanded

    async def test_no_exit_keeps_the_bounded_probe(self):
        await self.travel(wait_for_exit=False, limit=120)

    async def test_stalled_walk_reuses_the_verified_boundary(self):
        expanded = await self.travel(wait_for_exit=True, limit=64)
        self.assertLess(expanded, 8)
