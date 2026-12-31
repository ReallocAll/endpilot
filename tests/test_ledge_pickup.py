"""A ledge item needs an adjacent proved stance and its own Take receipt."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from bedrock_protocol import DataItemEntry, DataItemFloatPayload, DataItemInt64Payload

from endpilot.block_data import _hashes_for_name
from endpilot.entities import Entities
from endpilot._drop_attempt import collect_observed_drop
from endpilot._movement_entity_approach import PickupTarget
from native_ground import RegionNativeModel, forget_block, put_block


RUNTIME, ENTITY = 91, -91
ANCHOR = (3.5, 67.125, .5)
STANCE = (2, 66, 0)


class LedgePickup(IsolatedAsyncioTestCase):
    def fixture(self):
        movement, blocks = RegionNativeModel().fixture(2259)
        protocol = movement.packets.protocol
        b = protocol.binding
        entities = Entities(movement.packets, own_runtime_id=1)
        movement._entities = entities
        stone, = _hashes_for_name("minecraft:stone", protocol=2259)
        put_block(blocks, (3, 66, 0, 0), stone)
        put_block(blocks, (3, 68, 0, 0), stone)
        entities._on_packet(protocol.encode(b.AddItemActorPacket(
            id=ENTITY, runtime_id=RUNTIME,
            item=b.SerializedNetworkItemStackDescriptor(id=-569, stack_size=1),
            pos=b.Vec3(x=ANCHOR[0], y=ANCHOR[1], z=ANCHOR[2]))))
        entities._on_packet(protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=RUNTIME, new_position_x=ANCHOR[0], new_position_y=ANCHOR[1],
            new_position_z=ANCHOR[2], is_on_ground=True))))
        return movement, blocks, entities

    async def test_route_stops_below_item_and_does_not_claim_take(self):
        movement, blocks, entities = self.fixture()
        actor = entities.get(RUNTIME)
        routes, packets, after_route = [], [], []
        protocol = movement.packets.protocol

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packets.append(protocol.decode(protocol.encode(packet)))
            if routes:
                after_route.append(packets[-1])

        def route(result, endpoint):
            routes.append((result, endpoint))

        with patch.object(movement, "_send_typed_input", side_effect=send):
            await movement._approach_drop(blocks, entities, actor, entities.get, ticks=100,
                deadline=asyncio.get_running_loop().time()+8, on_route_result=route)
        self.assertTrue(routes)
        result, endpoint = routes[0]
        self.assertEqual((result.status, result.stand_position, endpoint), ("reached", STANCE, STANCE))
        self.assertIsNotNone(entities.get(RUNTIME))
        self.assertFalse(any(max(abs(p.move.x), abs(p.move.y)) > .001 for p in after_route))
        self.assertLess(movement.state.feet_position[0], 3.)

    async def test_reaching_stance_never_substitutes_for_own_take(self):
        movement, blocks, entities = self.fixture()
        eye = (STANCE[0]+.5, STANCE[1]+1.62, STANCE[2]+.5)
        movement._positions.observe(eye, "Respawn")
        movement._positions.set_origin(eye)
        protocol = movement.packets.protocol
        packets = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packets.append(protocol.decode(protocol.encode(packet)))

        async def silent_wait(*args, timeout, **kwargs):
            await asyncio.sleep(timeout)
            raise TimeoutError

        movement.packets.wait_for_packet = silent_wait
        with patch.object(movement, "_send_typed_input", side_effect=send):
            with self.assertRaises(TimeoutError) as caught:
                await collect_observed_drop(entities, movement, RUNTIME, 1, ticks=20, timeout=.8, blocks=blocks)
        self.assertIsNone(caught.exception.pickup_progress.take)
        self.assertTrue(caught.exception.pickup_progress.pickup_routes)
        self.assertEqual(caught.exception.pickup_progress.pickup_routes[0].result.status, "reached")
        self.assertIsNotNone(entities.get(RUNTIME))
        self.assertFalse(any(max(abs(p.move.x), abs(p.move.y)) > .001 for p in packets))

    async def test_off_center_near_item_moves_without_claiming_pickup(self):
        movement, blocks, entities = self.fixture()
        protocol = movement.packets.protocol
        b = protocol.binding
        anchor = (1.72, 66.125, .5)
        entities._on_packet(protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=RUNTIME, new_position_x=anchor[0], new_position_y=anchor[1],
            new_position_z=anchor[2], is_on_ground=True))))
        eye = (.61, 67.62, .5)
        movement._positions.observe(eye, "Respawn")
        movement._positions.set_origin(eye)
        packets = []

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packets.append(protocol.decode(protocol.encode(packet)))

        with patch.object(movement, "_send_typed_input", side_effect=send):
            with self.assertRaises(TimeoutError) as caught:
                await collect_observed_drop(entities, movement, RUNTIME, 1, ticks=20, timeout=1, blocks=blocks)
        progress = caught.exception.pickup_progress
        self.assertEqual(progress.pickup_routes[0].result.status, "reached")
        self.assertEqual(progress.pickup_routes[0].result.stand_position, (0, 66, 0))
        self.assertTrue(any(max(abs(p.move.x), abs(p.move.y)) > .001 for p in packets))
        self.assertIsNone(progress.take)
        self.assertIsNotNone(entities.get(RUNTIME))

    def test_off_center_approach_requires_observed_head_clearance(self):
        movement, blocks, entities = self.fixture()
        anchor = (1.72, 66.125, .5)
        pickup = PickupTarget(blocks, entities.actors, entities.get(RUNTIME), entities.get,
                              (0, 66, 0), False, None)
        feet = (.61, 66., .5)
        self.assertIs(pickup.clearance(feet, anchor, approach=True), True)
        forget_block(blocks, (1, 67, 0, 0))
        self.assertIsNot(pickup.clearance(feet, anchor, approach=True), True)

    def test_item_height_gap_and_grounded_support_must_be_observed(self):
        for fault in (None, "blocked", "unknown_gap", "unknown_support", "airborne"):
            with self.subTest(fault=fault):
                movement, blocks, entities = self.fixture()
                protocol = movement.packets.protocol
                if fault == "blocked":
                    stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                    put_block(blocks, (3, 67, 0, 0), stone)
                elif fault == "unknown_gap":
                    forget_block(blocks, (3, 67, 0, 0))
                elif fault == "unknown_support":
                    forget_block(blocks, (3, 66, 0, 0))
                elif fault == "airborne":
                    b = protocol.binding
                    entities._on_packet(protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                        runtime_id=RUNTIME, new_position_x=ANCHOR[0], new_position_y=ANCHOR[1],
                        new_position_z=ANCHOR[2], is_on_ground=False))))
                pickup = PickupTarget(blocks, entities.actors, entities.get(RUNTIME), entities.get,
                                      STANCE, False, None)
                feet = (STANCE[0]+.5, STANCE[1], STANCE[2]+.5)
                if fault is None:
                    self.assertIs(pickup.clearance(feet, ANCHOR), True)
                    self.assertIsNot(pickup.clearance(feet, ANCHOR, approach=True), True)
                else:
                    self.assertIsNot(pickup.clearance(feet, ANCHOR), True)

    def overhang(self, fault=None):
        movement, blocks, entities = self.fixture()
        p = movement.packets.protocol; b = p.binding
        scale = 2. if fault == "scale" else 1.
        width = .3 if fault == "size" else .25
        data = b.SynchedActorData.CopyableDataList(data=[
            DataItemEntry(id=k, payload=DataItemInt64Payload(value=0)) for k in (0, 92)
        ] + [DataItemEntry(id=k, payload=DataItemFloatPayload(value=v))
             for k, v in ((38, scale), (53, width), (54, .25))])
        if fault != "no_metadata":
            entities._on_packet(p.encode(b.SetActorDataPacket(id=RUNTIME, packed_items=data)))
        anchor = (4.125 if fault == "no_overlap" else 4.0625, 67.125, .5)
        entities._on_packet(p.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
            runtime_id=RUNTIME, new_position_x=anchor[0], new_position_y=anchor[1],
            new_position_z=anchor[2], is_on_ground=fault != "airborne"))))
        if fault == "unknown_support":
            forget_block(blocks, (3, 66, 0, 0))
        target = PickupTarget(blocks, entities.actors, entities.get(RUNTIME), entities.get,
                              (4, 66, 0), False, None)
        return movement, blocks, entities, target, anchor

    def test_overhang_requires_live_dimensions_ground_and_observed_support(self):
        for fault in (None, "no_metadata", "scale", "size", "unknown_support", "no_overlap", "airborne"):
            with self.subTest(fault=fault):
                _, _, _, target, anchor = self.overhang(fault)
                self.assertEqual(target.anchor(), anchor if fault is None else None)

    async def test_overhang_plans_safe_stance_without_own_take(self):
        movement, blocks, entities, target, _ = self.overhang()
        eye = (4.5, 67.62, .5)
        movement._positions.observe(eye, "Respawn"); movement._positions.set_origin(eye)
        routes = []
        async def send(packet, before_send=None):
            if before_send: before_send()
        with patch.object(movement, "_send_typed_input", side_effect=send):
            await movement._approach_drop(blocks, entities, entities.get(RUNTIME), entities.get, ticks=80,
                deadline=asyncio.get_running_loop().time()+3, on_route_result=lambda r, e: routes.append((r, e)))
        self.assertTrue(routes)
        self.assertEqual((routes[0][0].status, routes[0][0].stand_position), ("reached", (4, 66, 0)))
        self.assertIsNotNone(entities.get(RUNTIME))
