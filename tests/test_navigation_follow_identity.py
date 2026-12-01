"""Exercise navigation identity through the public SDK and protocol observations."""

import asyncio
import json
from dataclasses import FrozenInstanceError, asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from endpilot import AllGoal, AnyGoal, EntityNearGoal, FootGoal, NavigationRules, NavigationTarget
from endpilot.entities import Entities
from endpilot.movement import Movement
import test_navigation_edit_execution as fixtures
from test_placement import _PlacementHarness
from test_scheduled_input import ManualClock


ACTOR = -209
RUNTIME = 42
PLAYER = "minecraft:player"
VILLAGER = "minecraft:villager_v2"
SELECTED = UUID("9dcd9222-9ebd-4a9d-afae-76ad79993f62")
OTHER = UUID("99b8a43b-83c0-4a20-9d83-db5dcf074539")
RULES = NavigationRules(search_radius=5, vertical_radius=0, max_digs=0, max_placements=0,
                        allow_sprinting=False, allow_swimming=False, allow_parkour=False)


class NavigationFollowIdentityTests(_PlacementHarness):
    corridor = fixtures.NavigationEditExecutionTests.corridor

    async def asyncSetUp(self):
        await super().asyncSetUp()
        movement = self.movement = Movement(self.packets, 7)
        movement._unsubscribe = self.packets.subscribe_raw(movement._on_packet)
        self.bot._movement = self.blocks.movement = self.containers.movement = movement
        self.bot._inventory = self.inventory
        self.bot._session = SimpleNamespace(close=AsyncMock())
        self.bot._creative.close = lambda: None
        entities = self.bot._entities = movement._entities = Entities(self.packets, own_runtime_id=7)
        entities.start()
        self.addAsyncCleanup(self.bot.close)
        await self.corridor()

    def roster(self, uuid, entity_id):
        b = self.b
        return b.PlayerListPacket(entries=[b.PlayerListPacket.AddEntry(
            action=b.PlayerListPacketType.ADD, uuid=uuid, id=entity_id, name="Peer",
        )])

    def player(self, uuid, entity_id, runtime_id, x):
        b = self.b
        return b.AddPlayerPacket(
            uuid=uuid, runtime_id=runtime_id, name="Peer", pos=b.Vec3(x=x, y=100, z=.5),
            abilities_data=b.SerializedAbilitiesData(target_player=entity_id),
        )

    async def test_player_snapshot_identifies_the_live_spawn_and_serializes(self):
        await self.deliver(self.roster(SELECTED, ACTOR))
        self.assertIsNone(self.bot.observed_navigation_target(RUNTIME))
        await self.deliver(self.player(SELECTED, ACTOR, RUNTIME, 1.5))

        target = self.bot.observed_navigation_target(RUNTIME)
        self.assertIsInstance(target, NavigationTarget)
        self.assertEqual(target.entity.name, "Peer")
        self.assertEqual((target.entity.entity_id, target.entity.actor_type), (ACTOR, PLAYER))
        self.assertEqual(target.feet_position, (1.5, 100, .5))
        self.assertEqual(json.loads(json.dumps(asdict(target)))["player_uuid"], str(SELECTED))
        with self.assertRaises(FrozenInstanceError):
            target.player_uuid = str(OTHER)

        normalized = EntityNearGoal(ACTOR, .25, expected_player_uuid=SELECTED.hex.upper())
        self.assertEqual(normalized.expected_player_uuid, str(SELECTED))
        self.assertEqual(self.bot.plan_navigation(normalized, rules=RULES).endpoint, (1, 100, 0))
        await self.deliver(self.b.MovePlayerPacket(
            player_id=RUNTIME, pos=self.b.Vec3(x=2.5, y=101.62, z=.5), on_ground=True,
        ))
        self.assertAlmostEqual(self.bot.observed_navigation_target(RUNTIME).feet_position[1], 100, places=4)
        self.assertEqual(self.bot.plan_navigation(normalized, rules=RULES).endpoint, (2, 100, 0))
        self.assertEqual(self.wire.sent, [])

    async def test_same_name_and_ids_cannot_substitute_a_different_player_uuid(self):
        await self.deliver(self.roster(SELECTED, ACTOR), self.player(SELECTED, ACTOR, RUNTIME, 1.5))
        original = self.bot.observed_navigation_target(RUNTIME)
        goal = EntityNearGoal(ACTOR, .25, expected_actor_type=PLAYER, expected_player_uuid=original.player_uuid)
        async with self.movement._action_lock:
            queued = asyncio.create_task(self.bot.navigate(goal, rules=RULES, follow=True))
            await asyncio.sleep(0)
            await self.deliver(self.b.RemoveActorPacket(entity_id=ACTOR),
                               self.roster(OTHER, ACTOR), self.player(OTHER, ACTOR, RUNTIME, 3.5))
        result = await queued
        current = self.bot.observed_navigation_target(RUNTIME)
        self.assertEqual((current.entity.name, current.entity.entity_id, current.entity.runtime_id),
                         (original.entity.name, ACTOR, RUNTIME))
        self.assertEqual(current.player_uuid, str(OTHER))
        self.assertEqual((result.status, result.frames, self.wire.sent), ("unknown", 0, []))

        self.assertEqual(self.bot.plan_navigation(goal, rules=RULES).status, "unknown")
        for follow in (False, True):
            result = await self.bot.navigate(goal, rules=RULES, follow=follow)
            self.assertEqual((result.status, result.frames), ("unknown", 0))
        self.assertEqual(self.wire.sent, [])
        correct = EntityNearGoal(ACTOR, .25, expected_actor_type=PLAYER, expected_player_uuid=OTHER)
        for candidate in (EntityNearGoal(ACTOR, .25), correct, AnyGoal((goal, correct))):
            self.assertEqual(self.bot.plan_navigation(candidate, rules=RULES).endpoint, (3, 100, 0))
        self.assertEqual(self.bot.plan_navigation(AllGoal((goal, correct)), rules=RULES).status, "unknown")

    async def test_transport_rejects_direction_after_the_bound_player_changes(self):
        b = self.b
        for follow, frame, change in ((True, 1, "uuid"), (True, 2, "uuid"), (True, 1, "removed"),
                                      (True, 2, "death"), (True, 1, "same_uuid_new_instance"),
                                      (False, 1, "uuid")):
            with self.subTest(follow=follow, frame=frame, change=change):
                await self.corridor()
                await self.deliver(self.roster(SELECTED, ACTOR), self.player(SELECTED, ACTOR, RUNTIME, 4.5))
                goal = EntityNearGoal(ACTOR, .25, expected_actor_type=PLAYER, expected_player_uuid=SELECTED)
                send = self.packets.send
                directions = 0

                async def replace_before_send(packet, **kwargs):
                    nonlocal directions
                    if isinstance(packet, b.PlayerAuthInputPacket) and (packet.move.x or packet.move.y):
                        directions += 1
                        if directions == frame:
                            if change == "death":
                                await self.deliver(b.ActorEventPacket(
                                    runtime_id=RUNTIME, event_id=b.ActorEvent.DEATH, data=0,
                                ))
                            else:
                                updates = [b.RemoveActorPacket(entity_id=ACTOR)]
                                if change != "removed":
                                    uuid = OTHER if change == "uuid" else SELECTED
                                    updates.extend((self.roster(uuid, ACTOR), self.player(uuid, ACTOR, RUNTIME, 3.5)))
                                await self.deliver(*updates)
                    return await send(packet, **kwargs)

                with patch.object(self.packets, "send", replace_before_send), ManualClock().patch_movement():
                    result = await self.bot.navigate(goal, rules=RULES, follow=follow, timeout=2)
                inputs = [packet for packet in self.wire.sent if isinstance(packet, b.PlayerAuthInputPacket)]
                self.assertEqual(directions, frame)
                self.assertEqual((result.status, result.frames), ("unknown", frame - 1))
                self.assertEqual(sum(bool(packet.move.x or packet.move.y) for packet in inputs), frame - 1)
                if frame > 1:
                    self.assertEqual((inputs[-1].move.x, inputs[-1].move.y), (0., 0.))

    async def test_transport_allows_the_original_player_to_move_during_submission(self):
        b = self.b
        await self.deliver(self.roster(SELECTED, ACTOR), self.player(SELECTED, ACTOR, RUNTIME, 4.5))
        goal = EntityNearGoal(ACTOR, .25, expected_player_uuid=SELECTED)
        send = self.packets.send
        moved = False

        async def move_before_send(packet, **kwargs):
            nonlocal moved
            if not moved and isinstance(packet, b.PlayerAuthInputPacket) and (packet.move.x or packet.move.y):
                moved = True
                await self.deliver(b.MovePlayerPacket(
                    player_id=RUNTIME, pos=b.Vec3(x=3.5, y=101.62, z=.5), on_ground=True,
                ))
            return await send(packet, **kwargs)

        with patch.object(self.packets, "send", move_before_send), ManualClock().patch_movement():
            result = await self.bot.navigate(goal, rules=RULES, follow=True, ticks=1)
        self.assertTrue(moved)
        self.assertEqual((result.status, result.frames), ("budget", 1))

    async def test_cancelling_queued_direction_releases_existing_input_and_the_action(self):
        b = self.b
        await self.deliver(self.roster(SELECTED, ACTOR), self.player(SELECTED, ACTOR, RUNTIME, 4.5))
        goal = EntityNearGoal(ACTOR, .25, expected_player_uuid=SELECTED)
        send = self.packets.send
        queue = asyncio.Event()
        directions = 0

        async def pause_before_send(packet, **kwargs):
            nonlocal directions
            if isinstance(packet, b.PlayerAuthInputPacket) and (packet.move.x or packet.move.y):
                directions += 1
                if directions == 2:
                    queue.set()
                    await asyncio.Future()
            return await send(packet, **kwargs)

        with patch.object(self.packets, "send", pause_before_send), ManualClock().patch_movement():
            pending = asyncio.create_task(self.bot.navigate(goal, rules=RULES, follow=True))
            self.addAsyncCleanup(self.stop_task, pending)
            await asyncio.wait_for(queue.wait(), 2)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 2)
        inputs = [packet for packet in self.wire.sent if isinstance(packet, b.PlayerAuthInputPacket)]
        self.assertEqual(sum(bool(packet.move.x or packet.move.y) for packet in inputs), 1)
        self.assertEqual((inputs[-1].move.x, inputs[-1].move.y), (0., 0.))
        self.assertFalse(self.movement._action_lock.locked())
        self.assertEqual(self.bot._entities._health_observers, [])
        with ManualClock().patch_movement():
            result = await self.bot.navigate(FootGoal((2, 100, 0)), rules=RULES)
        self.assertEqual((result.status, result.stand_position), ("reached", (2, 100, 0)))

    async def test_a_new_round_can_bind_the_same_player_uuid_to_a_new_actor_id(self):
        await self.deliver(self.roster(SELECTED, ACTOR), self.player(SELECTED, ACTOR, RUNTIME, 1.5))
        original = self.bot.observed_navigation_target(RUNTIME)
        next_id = ACTOR - 1
        await self.deliver(self.b.RemoveActorPacket(entity_id=ACTOR),
                           self.roster(SELECTED, next_id), self.player(SELECTED, next_id, RUNTIME + 1, 2.5))
        latest = self.bot.observed_navigation_target(RUNTIME + 1)
        self.assertIsNone(self.bot.observed_navigation_target(RUNTIME))
        self.assertEqual((latest.entity.entity_id, latest.player_uuid), (next_id, original.player_uuid))
        goal = EntityNearGoal(next_id, .25, expected_actor_type=PLAYER, expected_player_uuid=original.player_uuid)
        with ManualClock().patch_movement():
            result = await self.bot.navigate(goal, rules=RULES)
        self.assertEqual((result.status, result.stand_position), ("reached", (2, 100, 0)))

    async def villager(self, *, actor_type=VILLAGER, x=1.5):
        b = self.b
        metadata = b.SynchedActorData.CopyableDataList(data=[
            b.DataItemEntry(id=key, payload=kind(value=value))
            for key, kind, value in (
                (0, b.DataItemInt64Payload, 0), (92, b.DataItemInt64Payload, 0),
                (38, b.DataItemFloatPayload, 1.0), (53, b.DataItemFloatPayload, .6),
                (54, b.DataItemFloatPayload, 1.9),
            )
        ])
        await self.deliver(b.AddActorPacket(
            entity_id=ACTOR, runtime_id=RUNTIME, actor_type=actor_type, pos=b.Vec3(x=x, y=100, z=.5),
            velocity=b.Vec3(y=-.00001), data=metadata,
        ))

    async def test_moving_villager_keeps_navigation_feet_after_cursor_geometry_is_invalidated(self):
        await self.villager()
        b = self.b
        await self.deliver(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=RUNTIME, is_on_ground=True, rot_y_head=1,
        )))
        self.assertEqual(self.bot.observed_entity_geometry(RUNTIME).feet_position, (1.5, 100, .5))
        await self.deliver(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=RUNTIME, new_position_x=2.5,
        )))
        self.assertIsNone(self.bot.observed_entity_geometry(RUNTIME).feet_position)
        target = self.bot.observed_navigation_target(RUNTIME)
        self.assertEqual((target.feet_position, target.player_uuid), ((2.5, 100, .5), None))
        goal = EntityNearGoal(target.entity.entity_id, .25, expected_actor_type=target.entity.actor_type)
        self.assertEqual(self.bot.plan_navigation(goal, rules=RULES).endpoint, (2, 100, 0))
        self.assertEqual(self.wire.sent, [])

    async def test_removed_or_dead_villager_cannot_advance_the_bound_navigation(self):
        b = self.b
        await self.villager()
        goal = EntityNearGoal(ACTOR, .25, expected_actor_type=VILLAGER)
        async with self.movement._action_lock:
            queued = asyncio.create_task(self.bot.navigate(goal, rules=RULES, follow=True))
            await asyncio.sleep(0)
            await self.deliver(b.ActorEventPacket(runtime_id=RUNTIME, event_id=b.ActorEvent.DEATH, data=0))
            self.assertIsNone(self.bot.observed_navigation_target(RUNTIME))
            result = await asyncio.wait_for(queued, 1)
            await self.deliver(b.RemoveActorPacket(entity_id=ACTOR))
            await self.villager(actor_type="minecraft:cow")
        self.assertEqual((result.status, result.frames, self.wire.sent), ("unknown", 0, []))
        self.assertIsNone(self.bot.observed_navigation_target(RUNTIME))
        self.assertEqual(self.bot.plan_navigation(goal, rules=RULES).status, "unknown")
        self.assertEqual(self.bot.plan_navigation(AnyGoal((goal, FootGoal((0, 100, 0)))), rules=RULES).status, "found")
