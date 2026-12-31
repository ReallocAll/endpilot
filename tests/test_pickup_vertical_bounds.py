"""The first live pickup route accounts for the observed height of the item."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._drop_attempt import collect_observed_drop
from endpilot.block_data import _hashes_for_name
from endpilot.entities import Entities
from endpilot.navigation import NavigationRules
from native_ground import RegionNativeModel, put_block


class PickupVerticalBounds(IsolatedAsyncioTestCase):
    async def test_observed_item_five_levels_below_is_inside_first_search(self):
        for falling in (False, True):
            with self.subTest(falling=falling):
                await self.observe_route(falling)

    async def observe_route(self, falling):
        movement, blocks = RegionNativeModel().fixture(2225)
        protocol = movement.packets.protocol
        b = protocol.binding
        entities = Entities(movement.packets, own_runtime_id=1)
        movement._entities = entities
        readers = []

        def subscribe(callback):
            readers.append(callback)
            return lambda: readers.remove(callback)

        movement.packets.subscribe_raw = subscribe
        stone, = _hashes_for_name("minecraft:stone", protocol=2225)
        air, = _hashes_for_name("minecraft:air", protocol=2225)
        for x in range(-8, 12):
            for z in range(-8, 9):
                top = 65 - min(max(x, 0), 5) if -1 <= z <= 1 else 65
                for y in range(60, 66):
                    put_block(blocks, (x, y, z, 0), stone if y <= top else air)
                    put_block(blocks, (x, y, z, 1), air)

        def report(y, ground):
            raw = protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                runtime_id=91, new_position_y=y, is_on_ground=ground)))
            entities._on_packet(raw)
            for reader in tuple(readers):
                reader(raw)

        y = 65.125 if falling else 61.125
        entities._on_packet(protocol.encode(b.AddItemActorPacket(
            id=-91, runtime_id=91,
            item=b.SerializedNetworkItemStackDescriptor(id=3, stack_size=1),
            pos=b.Vec3(x=6.5, y=y, z=.5))))
        report(y, not falling)
        selected = []
        directional = []

        def guard(view):
            if view.phase == "adopted":
                selected.append(view.plan)
                return False
            return True

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            if packet.move.x or packet.move.y:
                directional.append(packet)

        async def land():
            await asyncio.sleep(.06)
            self.assertFalse(directional)
            self.assertFalse(selected)
            report(61.125, True)

        landing = asyncio.create_task(land()) if falling else None
        try:
            with patch.object(movement, "_send_typed_input", side_effect=send):
                with self.assertRaisesRegex(RuntimeError, "pickup route refused"):
                    await collect_observed_drop(entities, movement, 91, 1, ticks=120,
                                                timeout=3, blocks=blocks, route_guard=guard)
        finally:
            if landing is not None:
                await landing
        self.assertFalse(directional)
        (plan,) = selected
        self.assertEqual(plan.rules.vertical_radius, 5)
        self.assertEqual(plan.rules.search_radius, NavigationRules().search_radius)
        self.assertEqual(plan.rules.max_expansions, NavigationRules().max_expansions)
        self.assertEqual((plan.rules.max_digs, plan.rules.max_placements), (0, 0))
        self.assertEqual(plan.endpoint[1], 61)
