"""Pickup gap failures must not erase or invent live launch evidence."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.block_data import _hashes_for_name
from endpilot._route_action import NavigationRun
from endpilot._route_recovery import walk_failure_stamp
from native_ground import put_block
import test_public_wire_receipts as core


class PickupGapReplan(IsolatedAsyncioTestCase):
    bot, peer, connect, task, applied = (core.CoreContracts.bot, core.CoreContracts.peer,
        core.CoreContracts.connect, core.CoreContracts.task, core.CoreContracts.applied)
    pickup_world = core.CoreContracts.pickup_world
    play, block, slot, drop = (core.CoreContracts.play, core.CoreContracts.block,
                               core.CoreContracts.slot, core.CoreContracts.drop)

    async def test_unconfirmed_gap_is_deferred_without_deferring_grounded_step(self):
        bot, wire = await self.pickup_world(protocol=2169)
        # Cropped observed local terrain: rows are x=-3..1, columns z=3..6.
        legend = {"a": "air", "g": "grass_block", "d": "dirt",
                  "l": "spruce_leaves", "w": "spruce_log"}
        layers = {99: ("gggd", "aawa", "llla", "llll", "lwll"),
                  100: ("aaag", "aaaa", "aaaa", "alaa", "lwla"),
                  101: ("aaaa", "aaal", "aala", "aaaa", "alaa")}
        cells = [((x-3, y, z+3), "minecraft:" + legend[c])
                 for y, rows in layers.items() for x, row in enumerate(rows)
                 for z, c in enumerate(row)]
        await self.applied(bot, wire,
            *(self.block(p, _hashes_for_name(name, protocol=2169)[0]) for p, name in cells),
            self.drop(position=(-.4, 100.125, 4.667)))
        bot._live.movement._reports.observed_ground = None
        runs, checks = [], []
        original = NavigationRun._start

        def start(run):
            original(run)
            runs.append(run)

        def guard(route):
            if route.phase == "adopted" and not checks:
                run = runs[-1]
                source, destination = (-3, 100, 3), (-1, 100, 3)
                departure = run.world.ordinary_departure()
                centered = run.world.graph.edge(source, destination)
                nonordinary = run.world.graph.edge(source, destination, allow_ordinary=False)
                pose = run.actor._unreported_ground_pose(run.world.blocks)
                stamp = walk_failure_stamp(run.actor, run.world, run.world.graph, pose)
                run.walk_recovery.unresolved_walk_cycle(source, destination, None, live_departure=True)
                edge = (source, destination)
                deferred = run.walk_recovery.deferred(edge, stamp) is not None
                adjacent = ((-3, 100, 3), (-3, 100, 4))
                other = run.walk_recovery.deferred(adjacent, stamp) is not None
                certificate = run.walk_recovery.handoff_for(run.cursor.plan, edge)
                run.actor._reports.observed_ground = True
                grounded_stamp = walk_failure_stamp(run.actor, run.world, run.world.graph,
                                                     run.actor._unreported_ground_pose(run.world.blocks))
                grounded = run.walk_recovery.deferred(edge, grounded_stamp) is not None
                put_block(run.world.blocks, (-2, 99, 3, 0),
                          _hashes_for_name("minecraft:stone", protocol=2169)[0])
                changed = run.walk_recovery.deferred(edge, stamp) is not None
                checks.append((departure, centered, nonordinary, deferred, other,
                               certificate, grounded, changed))
                return False
            return True

        with patch.object(NavigationRun, "_start", start):
            try:
                await bot.collect_drop(bot.observed_drops[0], ticks=20, timeout=1, route_guard=guard)
            except (TimeoutError, RuntimeError):
                pass
        self.assertEqual(len(checks), 1)
        departure, centered, nonordinary, deferred, other, certificate, grounded, changed = checks[0]
        self.assertIsNone(departure)
        self.assertIs(centered, True)
        self.assertIs(nonordinary, False)
        self.assertTrue(deferred)
        self.assertFalse(other)
        self.assertIsNone(certificate)
        self.assertFalse(grounded)
        self.assertFalse(changed)
