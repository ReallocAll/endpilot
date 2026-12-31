"""A failed gap launch is local to one departure, regardless of the goal."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal
from endpilot.block_data import _hashes_for_name
from endpilot._route_action import NavigationRun
from native_ground import put_block
import test_public_wire_receipts as core


class PickupGapReplan(IsolatedAsyncioTestCase):
    bot, peer, connect, task, applied = (core.CoreContracts.bot, core.CoreContracts.peer,
        core.CoreContracts.connect, core.CoreContracts.task, core.CoreContracts.applied)
    pickup_world = core.CoreContracts.pickup_world
    play, block, slot, drop = (core.CoreContracts.play, core.CoreContracts.block,
                               core.CoreContracts.slot, core.CoreContracts.drop)

    async def gap_fixture(self, *, pickup=False):
        bot, wire = await self.pickup_world(protocol=2169)
        # Cropped observed local terrain: rows are x=-3..1, columns z=3..6.
        legend = {"a": "air", "g": "grass_block", "d": "dirt",
                  "l": "spruce_leaves", "w": "spruce_log"}
        layers = {99: ("gggd", "aawa", "llla", "llll", "lwll"),
                  100: ("aaag", "aaaa", "aaaa", "alaa", "lwla"),
                  101: ("aaaa", "aaal", "aala", "aaaa", "alaa")}
        cells = [((x - 3, y, z + 3), "minecraft:" + legend[c])
                 for y, rows in layers.items() for x, row in enumerate(rows)
                 for z, c in enumerate(row)]
        packets = [self.block(p, _hashes_for_name(name, protocol=2169)[0]) for p, name in cells]
        if pickup:
            packets.append(self.drop(position=(-.4, 100.125, 4.667)))
        await self.applied(bot, wire, *packets)
        bot._live.movement._reports.observed_ground = None
        return bot, wire

    async def check_refusal(self, *, pickup):
        bot, _ = await self.gap_fixture(pickup=pickup)
        runs, checks = [], []
        original = NavigationRun._start

        def start(run):
            original(run)
            runs.append(run)

        def guard(route):
            if route.phase != "adopted" or checks:
                return True
            run = runs[-1]
            recovery, graph = run.walk_recovery, run.world.graph
            edge = (-3, 100, 3), (-1, 100, 3)
            self.assertIsNone(run.world.ordinary_departure())
            self.assertIs(graph.edge(*edge), True)
            self.assertIs(graph.edge(*edge, allow_ordinary=False), False)
            self.assertIsNone(recovery.unresolved_walk_cycle(*edge, None, live_departure=True))
            self.assertIsNotNone(recovery.search_filter(graph, edge))
            self.assertIsNone(recovery.probe(graph, (edge[0], (-3, 100, 4))))
            self.assertFalse(recovery.proved_descent_handoff(*edge))
            self.assertIsNone(recovery.handoff_for(run.cursor.plan, edge))

            # The original edge can be retried after exhausting alternatives.
            # Repeating it without new launch evidence must not loop forever.
            repeated = recovery.unresolved_walk_cycle(*edge, None, live_departure=True)
            self.assertTrue(repeated())
            run.actor._reports.observed_ground = True
            self.assertIsNone(recovery.probe(graph, edge))
            self.assertFalse(repeated())
            run.actor._reports.observed_ground = None
            put_block(run.world.blocks, (-2, 99, 3, 0),
                      _hashes_for_name("minecraft:stone", protocol=2169)[0])
            self.assertIsNone(recovery.probe(graph, edge))
            self.assertIsNone(recovery.search_filter)
            checks.append(True)
            return False

        with patch.object(NavigationRun, "_start", start):
            if pickup:
                with self.assertRaises((TimeoutError, RuntimeError)):
                    await bot.collect_drop(bot.observed_drops[0], ticks=20, timeout=1, route_guard=guard)
            else:
                result = await bot.navigate(FootGoal((-1, 100, 3)), ticks=20, timeout=2, route_guard=guard)
                self.assertEqual(result.status, "stopped")
                self.assertFalse(result.input_release_unconfirmed)
        self.assertEqual(checks, [True])

    async def test_foot_goal_defers_unconfirmed_gap_without_descent_handoff(self):
        await self.check_refusal(pickup=False)

    async def test_unconfirmed_gap_is_deferred_without_deferring_grounded_step(self):
        await self.check_refusal(pickup=True)

    async def test_three_refusals_expire_independently_at_one_stance(self):
        bot, wire = await self.pickup_world(protocol=2169)
        source = (-3, 100, 3)
        landings = ((-1, 100, 3), (-3, 100, 1), (-3, 100, 5))
        grass, air, leaves = (_hashes_for_name("minecraft:" + name, protocol=2169)[0]
                              for name in ("grass_block", "air", "spruce_leaves"))
        await self.applied(bot, wire, self.block((-3, 99, 3), grass),
                           *(self.block((x, 99, z), leaves) for x, _, z in landings),
                           *(self.block((x, 99, z), air) for x, z in ((-2, 3), (-3, 2), (-3, 4))))
        bot._live.movement._reports.observed_ground = None
        runs = []
        original = NavigationRun._start

        def start(run):
            original(run)
            runs.append(run)

        def guard(route):
            if route.phase != "adopted":
                return True
            run = runs[-1]
            graph, recovery = run.world.graph, run.walk_recovery
            self.assertEqual(run.actor._foot_cell(run.actor.input_position), source)
            for target in landings:
                self.assertIs(graph.edge(source, target), True)
                self.assertIs(graph.edge(source, target, allow_ordinary=False), False)
                self.assertIsNone(recovery.unresolved_walk_cycle(source, target, None, live_departure=True))
            for target in landings:
                self.assertIsNotNone(recovery.search_filter(graph, (source, target)))
            put_block(run.world.blocks, (-1, 99, 3, 0), air)
            self.assertIsNone(recovery.search_filter(graph, (source, landings[0])))
            for target in landings[1:]:
                self.assertIsNotNone(recovery.search_filter(graph, (source, target)))
            return False

        with patch.object(NavigationRun, "_start", start):
            result = await bot.navigate(FootGoal((-4, 100, 3)), timeout=3, route_guard=guard)
        self.assertEqual(result.status, "stopped")
