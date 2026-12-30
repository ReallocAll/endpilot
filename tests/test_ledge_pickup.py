"""A ledge item needs an adjacent proved stance and its own Take receipt."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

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
