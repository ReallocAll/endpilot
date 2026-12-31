"""Counted collection keeps uncredited drops separate across attempts."""
from unittest import IsolatedAsyncioTestCase

from endpilot.block_data import _hashes_for_name
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
import test_public_wire_receipts as core


class CountedRecovery(IsolatedAsyncioTestCase):
    bot, peer, connect, task, applied = (core.CoreContracts.bot, core.CoreContracts.peer,
        core.CoreContracts.connect, core.CoreContracts.task, core.CoreContracts.applied)
    play, block, slot, drop = (core.CoreContracts.play, core.CoreContracts.block,
        core.CoreContracts.slot, core.CoreContracts.drop)

    async def test_uncredited_drop_then_second_target(self):
        for case in ("second", "stack", "overlap", "both", "incomplete_inventory"):
            with self.subTest(case=case):
                bot, wire = await self.play()
                dirt, = _hashes_for_name("minecraft:dirt", protocol=2225)
                await self.applied(bot, wire,
                    *(self.slot(index=i) for i in range(1, 35 if case == "incomplete_inventory" else 36)),
                    self.block(core.NEXT, dirt), self.block(core.TARGET, dirt))
                self.assertEqual(bot.inventory_observation_epoch is None, case == "incomplete_inventory")
                starts = []

                async def respond(packet):
                    for action, target in core.block_changes(packet):
                        if action != "START_DESTROY_BLOCK":
                            continue
                        starts.append(target)
                        runtime = 190 + len(starts)
                        packets = [self.block(target, HASHED_AIR_RUNTIME_ID),
                                   self.drop(runtime, position=tuple(x + .5 for x in target))]
                        if len(starts) == 2:
                            if case == "stack":
                                packets[-1].item = self.b.SerializedNetworkItemStackDescriptor(id=core.DIRT, stack_size=2)
                            if case in ("overlap", "both"):
                                packets.append(self.b.TakeItemActorPacket(item_id=191, actor_id=core.PLAYER))
                            if case == "both":
                                packets.append(self.slot(core.DIRT, 1))
                            packets.extend((self.b.TakeItemActorPacket(item_id=192, actor_id=core.PLAYER),
                                            self.slot(core.DIRT, 2 if case in ("both", "stack") else 1)))
                        await self.applied(bot, wire, *packets)

                wire.on_send = respond
                result = await bot.collect_by_count("minecraft:dirt", item_id=core.DIRT, count=1,
                                                    radius=2, ticks=0, search_radius=0, timeout=.4)
                if case == "both":
                    self.assertEqual((result.stop_reason, result.collected_count), ("count_reached", 2))
                    self.assertEqual([row.pickup_drop.runtime_id for row in result.results], [191, 192])
                    self.assertTrue(result.results[0].timed_out)
                    continue
                self.assertEqual(result.results[0].status, "pickup_unconfirmed")
                self.assertEqual(result.results[0].confirmed_item_count(core.DIRT), 0)
                if case == "incomplete_inventory":
                    self.assertEqual(starts, [core.NEXT])
                    self.assertEqual(result.stop_reason, "target_stopped")
                    continue
                self.assertEqual(starts, [core.NEXT, core.TARGET])
                if case == "overlap":
                    self.assertEqual(result.collected_count, 0)
                    self.assertNotEqual(result.stop_reason, "count_reached")
                else:
                    expected = 2 if case == "stack" else 1
                    self.assertEqual((result.stop_reason, result.collected_count), ("count_reached", expected))
                    self.assertEqual(result.results[1].pickup_drop.runtime_id, 192)
                    self.assertEqual(result.results[1].confirmed_item_count(core.DIRT), expected)
