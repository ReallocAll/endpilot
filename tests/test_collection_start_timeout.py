import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from endpilot import Bot
from endpilot import collection as collection_module
from endpilot.collection import BlockCollection, CollectionTargetQueue, _BlockCollector


FIRST = (1, 64, 0)
SECOND = (2, 64, 0)
THIRD = (3, 64, 0)
FOURTH = (4, 64, 0)


class Collector(_BlockCollector):
    def __init__(self):
        self.t = 0.
        self.cells = {FIRST: "first", SECOND: "second", THIRD: "third", FOURTH: "fourth"}
        self.snapshots = []
        self.calls = []
        self.hook = None
        self.dead = False

        def observe(position):
            self.snapshots.append((position, self.cells[position]))
            return self.cells[position]

        blocks = SimpleNamespace(_mining_epoch=0, dimension_id=0, observed_block=observe,
                                 _check_mining_epoch=lambda _: None)
        super().__init__(blocks, SimpleNamespace(_server_disconnected=False), None, None)

    async def _run(self, operation, *, before_cleanup=None):
        try:
            return await operation
        finally:
            if before_cleanup is not None:
                before_cleanup()

    async def _collect_one(self, position, before, dimension, *, timeout, **kw):
        self.calls.append((position, before, timeout))
        if self.hook is not None:
            self.hook(position)
        status = "collected" if self.cells[position] == before else "target_changed"
        return BlockCollection(position, status, before)


class CollectionStartTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_expiry_preserves_prefix_and_already_observed_positions(self):
        collector = Collector()
        def finish(position):
            if position == FIRST:
                collector.t = .25
                collector.cells[SECOND] = "changed"
        collector.hook = finish
        with patch.object(collection_module, "monotonic", lambda: collector.t):
            result = await collector.collect_targets(None, [FIRST, SECOND],
                                                     timeout=2.5, target_start_timeout=.25)
        self.assertEqual(result.positions, (FIRST, SECOND))
        self.assertEqual([(r.position, r.status) for r in result.results], [(FIRST, "collected")])
        self.assertIsNone(result.active)
        self.assertEqual(collector.snapshots, [(FIRST, "first"), (SECOND, "second")])
        self.assertEqual(collector.calls, [(FIRST, "first", 2.5)])

    async def test_roomy_or_default_budget_preserves_per_target_timeout_and_identities(self):
        for budget in (None, 5.):
            collector = Collector()
            def finish(position):
                if position == FIRST:
                    collector.t = .25
                    collector.cells[SECOND] = "changed"
            collector.hook = finish
            with patch.object(collection_module, "monotonic", lambda: collector.t):
                result = await collector.collect_targets(
                    None, [FIRST, SECOND], timeout=2.5, target_start_timeout=budget)
            self.assertEqual([r.status for r in result.results], ["collected", "target_changed"])
            self.assertEqual(collector.calls, [(FIRST, "first", 2.5), (SECOND, "second", 2.5)])

    async def test_expiry_behind_lock_starts_nothing(self):
        collector = Collector()
        async with collector._lock:
            with patch.object(collection_module, "monotonic", lambda: collector.t):
                task = asyncio.create_task(collector.collect_targets(
                    None, [FIRST, SECOND], target_start_timeout=1.))
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                collector.t = 1.
        result = await task
        self.assertEqual(result.positions, (FIRST, SECOND))
        self.assertEqual(result.results, ())
        self.assertEqual(collector.calls, [])

    async def test_additions_before_cutoff_are_snapshotted_and_late_ones_rejected(self):
        collector = Collector()
        queue = CollectionTargetQueue()
        def finish(position):
            self.assertEqual(queue.extend([FIRST, THIRD, THIRD]), (THIRD,))
            collector.t = 1.
            with self.assertRaisesRegex(RuntimeError, "deadline has expired"):
                queue.extend([FOURTH])
        collector.hook = finish
        with patch.object(collection_module, "monotonic", lambda: collector.t):
            result = await collector.collect_targets(None, [FIRST, SECOND],
                count=4, additions=queue, target_start_timeout=1.)
        self.assertEqual(result.positions, (FIRST, SECOND, THIRD))
        self.assertEqual([r.position for r in result.results], [FIRST])
        self.assertEqual(collector.snapshots, [(FIRST,"first"),(SECOND,"second"),(THIRD,"third")])
        with self.assertRaisesRegex(RuntimeError, "not open"):
            queue.extend([FOURTH])

    async def test_zero_and_bad_start_timeout(self):
        collector = Collector()
        result = await collector.collect_targets(None, [FIRST], target_start_timeout=0.)
        self.assertEqual((result.positions, result.results), ((FIRST,), ()))
        self.assertEqual(collector.calls, [])
        for value in (-1., float("inf"), float("nan"), True):
            with self.assertRaises(ValueError):
                await collector.collect_targets(None, [FIRST], target_start_timeout=value)

    async def test_public_bot_forwards_opt_in(self):
        collector = Collector()
        bot = SimpleNamespace(_require_inventory_enabled=lambda: None, _block_collector=collector)
        result = await Bot.collect_targets(bot, [FIRST], target_start_timeout=0.)
        self.assertEqual((result.positions, result.results), ((FIRST,), ()))
