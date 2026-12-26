"""A read-only plan cooperates with packet observations without submitting input."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import Bot
from endpilot.block_data import _hashes_for_name
from endpilot.entities import Entities
from endpilot.movement import _NavigationEditResources
from endpilot.navigation import EntityNearGoal, FootGoal, NavigationRules
import test_navigation_contact_ascent as contact


RULES = NavigationRules(max_digs=0, max_placements=0, allow_sprinting=False,
                        allow_parkour=False, allow_swimming=False)
GOAL = FootGoal((16, 67, 160))


class AsyncPlan(IsolatedAsyncioTestCase):
    def fixture(self):
        return contact.ContactAscent().fixture()

    async def test_static_public_plan_matches_and_yields_without_input(self):
        owner, blocks = self.fixture()
        bot = Bot("Plan", protocol=2259)
        bot._movement, bot._blocks = owner, blocks
        expected = bot.plan_navigation(GOAL, rules=RULES)
        self.assertEqual(expected.status, "found")
        with patch("endpilot.movement._NAVIGATION_SEARCH_SLICE_NS", 1), \
                patch.object(owner, "_send_typed_input") as send:
            work = asyncio.create_task(bot.plan_navigation_async(GOAL, rules=RULES))
            await asyncio.sleep(0)
            self.assertFalse(work.done())
            # A real decoded unrelated terrain notice can be processed without
            # invalidating the read set or changing the planned route.
            b = owner.packets.protocol.binding
            blocks._on_packet(owner.packets.protocol.encode(b.UpdateBlockPacket(
                pos=b.BlockPos(x=100, y=70, z=100),
                runtime_id=_hashes_for_name("minecraft:stone", protocol=2259)[0])))
            actual = await work
            send.assert_not_called()
        self.assertEqual(actual, expected)
        self.assertIsNone(blocks._collect_navigation_reads)
        self.assertIsNone(getattr(blocks, "_navigation_block_cache", None))

    async def test_default_slice_services_packet_callback_on_long_search(self):
        owner, blocks = self.fixture()
        p = owner.packets.protocol
        b = p.binding
        stone = _hashes_for_name("minecraft:stone", protocol=2259)[0]
        air = _hashes_for_name("minecraft:air", protocol=2259)[0]
        goal = FootGoal((30, 66, 159))
        # Known dry plane with a two-high closed ring around the target.
        for x in range(-7, 44):
            for z in range(134, 185):
                for y in range(64, 70):
                    solid = y <= 65 or (66 <= y <= 67 and max(abs(x - 30), abs(z - 159)) == 1)
                    blocks._updates[x, y, z, 0] = stone if solid else air
                    blocks._updates[x, y, z, 1] = air
        rules = replace(RULES, search_radius=24, vertical_radius=2, max_expansions=512)
        expected = owner.plan_navigation(blocks, goal, rules)
        self.assertEqual((expected.status, expected.expanded), ("budget", 512))
        seen = []
        with patch.object(owner, "_send_typed_input") as send:
            work = asyncio.create_task(owner.plan_navigation_async(blocks, goal, rules))
            def receive():
                seen.append(not work.done())
                blocks._on_packet(p.encode(b.UpdateBlockPacket(
                    pos=b.BlockPos(x=100, y=70, z=100), runtime_id=stone)))
            asyncio.get_running_loop().call_soon(receive)
            actual = await work
            send.assert_not_called()
        self.assertEqual(seen, [True])
        self.assertEqual(actual, expected)

    async def test_watched_terrain_and_position_correction_discard_old_route(self):
        for fault in ("terrain", "pose"):
            with self.subTest(fault=fault):
                owner, blocks = self.fixture()
                b = owner.packets.protocol.binding
                with patch("endpilot.movement._NAVIGATION_SEARCH_SLICE_NS", 1), \
                        patch.object(owner, "_send_typed_input") as send:
                    work = asyncio.create_task(owner.plan_navigation_async(blocks, GOAL, RULES))
                    await asyncio.sleep(0)
                    self.assertFalse(work.done())
                    if fault == "terrain":
                        blocks._on_packet(owner.packets.protocol.encode(b.UpdateBlockPacket(
                            pos=b.BlockPos(x=18, y=65, z=159),
                            runtime_id=_hashes_for_name("minecraft:air", protocol=2259)[0])))
                    else:
                        owner._on_packet(owner.packets.protocol.encode(b.CorrectPlayerMovePredictionPacket(
                            tick=owner._tick-1, pos=b.Vec3(x=18.4, y=67.62, z=159.5),
                            pos_delta=b.Vec3(), on_ground=True)))
                    result = await work
                    send.assert_not_called()
                self.assertEqual((result.status, result.nodes), ("unknown", ()))

    async def test_goal_actor_move_and_resource_change_discard_old_route(self):
        for fault in ("entity", "resource"):
            with self.subTest(fault=fault):
                owner, blocks = self.fixture()
                b = owner.packets.protocol.binding
                kwargs = {}
                if fault == "entity":
                    owner._entities = Entities(owner.packets, own_runtime_id=1)
                    owner._entities._on_packet(owner.packets.protocol.encode(b.AddActorPacket(
                        entity_id=7, runtime_id=2, actor_type="minecraft:villager_v2",
                        pos=b.Vec3(x=16.5, y=67., z=160.5))))
                    goal = EntityNearGoal(7, .5)
                    rules = RULES
                    self.assertIsNotNone(owner._navigation_entity_feet(goal, None))
                else:
                    goal, rules = GOAL, replace(RULES, max_digs=1)
                    resource = ["previous"]
                    kwargs["edit_resources"] = lambda *_: _NavigationEditResources(snapshot=resource[0])
                with patch("endpilot.movement._NAVIGATION_SEARCH_SLICE_NS", 1), \
                        patch.object(owner, "_send_typed_input") as send:
                    work = asyncio.create_task(owner.plan_navigation_async(blocks, goal, rules, **kwargs))
                    await asyncio.sleep(0)
                    self.assertFalse(work.done())
                    if fault == "entity":
                        owner._entities._on_packet(owner.packets.protocol.encode(b.MoveActorDeltaPacket(
                            move_data=b.MoveActorDeltaData(runtime_id=2, is_on_ground=True,
                                new_position_x=17.5, new_position_y=67., new_position_z=160.5))))
                    else:
                        resource[0] = "changed"
                    result = await work
                    send.assert_not_called()
                self.assertEqual((result.status, result.nodes), ("unknown", ()))

    async def test_cancel_and_timeout_send_nothing_and_leave_no_collector(self):
        owner, blocks = self.fixture()
        with patch("endpilot.movement._NAVIGATION_SEARCH_SLICE_NS", 1), \
                patch.object(owner, "_send_typed_input") as send:
            too_short = await owner.plan_navigation_async(blocks, GOAL, RULES, timeout=0)
            self.assertEqual((too_short.status, too_short.nodes), ("budget", ()))
            work = asyncio.create_task(owner.plan_navigation_async(blocks, GOAL, RULES))
            await asyncio.sleep(0)
            self.assertFalse(work.done())
            work.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await work
            send.assert_not_called()
        self.assertIsNone(blocks._collect_navigation_reads)
        self.assertIsNone(getattr(blocks, "_navigation_block_cache", None))
