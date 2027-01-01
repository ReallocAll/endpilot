"""Pickup routes track the same item across supported height changes."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._movement_entity_approach import PickupTarget
from endpilot._drop_attempt import collect_observed_drop
from endpilot.block_data import _hashes_for_name, _SOURCE_WATER_HASH
from endpilot.entities import Entities
from endpilot.navigation import NavigationRules
from native_ground import RegionNativeModel, put_block


class PickupVerticalBounds(IsolatedAsyncioTestCase):
    def slope(self, start, *, grounded=True, version=2225):
        movement, blocks = RegionNativeModel().fixture(version)
        protocol = movement.packets.protocol
        b = protocol.binding
        entities = Entities(movement.packets, own_runtime_id=1)
        movement._entities = entities
        readers = []

        def subscribe(callback):
            readers.append(callback)
            return lambda: readers.remove(callback)

        movement.packets.subscribe_raw = subscribe
        stone, = _hashes_for_name("minecraft:stone", protocol=version)
        air, = _hashes_for_name("minecraft:air", protocol=version)
        for x in range(-8, 12):
            for z in range(-8, 9):
                top = 65 - min(max(x, 0), 5) if -1 <= z <= 1 else 65
                for y in range(60, 66):
                    put_block(blocks, (x, y, z, 0), stone if y <= top else air)
                    put_block(blocks, (x, y, z, 1), air)

        def report(x, y, z, ground=True):
            raw = protocol.encode(b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                runtime_id=91, new_position_x=x, new_position_y=y, new_position_z=z, is_on_ground=ground)))
            entities._on_packet(raw)
            for reader in tuple(readers):
                reader(raw)

        entities._on_packet(protocol.encode(b.AddItemActorPacket(
            id=-91, runtime_id=91,
            item=b.SerializedNetworkItemStackDescriptor(id=3, stack_size=1),
            pos=b.Vec3(x=start[0], y=start[1], z=start[2]))))
        report(*start, ground=grounded)
        return movement, blocks, entities, report

    async def test_dry_pursuit_can_park_when_a_falling_item_enters_water(self):
        for swimming in (False, True):
            with self.subTest(swimming=swimming):
                movement, blocks, entities, report = self.slope((6.5, 64.5, .5), grounded=False)
                put_block(blocks, (6, 61, 0, 0), _SOURCE_WATER_HASH)
                rules = NavigationRules(max_digs=0, max_placements=0, allow_swimming=swimming)
                action = asyncio.create_task(collect_observed_drop(
                    entities, movement, 91, 1, blocks=blocks, rules=rules, timeout=3, park_timeout=.03))
                try:
                    await asyncio.sleep(.1)
                    self.assertFalse(action.done())
                    report(6.5, 61.6, .5, ground=False)
                    if swimming:
                        await asyncio.sleep(.1)
                        self.assertFalse(action.done())
                    else:
                        with self.assertRaises(TimeoutError) as failure:
                            await asyncio.wait_for(asyncio.shield(action), 1)
                        self.assertTrue(action.done())
                        progress = failure.exception.pickup_progress
                        self.assertEqual(progress.charged_ticks, 0)
                        self.assertEqual(progress.pickup_routes[-1].result.reason, "pickup_parked")
                finally:
                    action.cancel()
                    await asyncio.gather(action, return_exceptions=True)

    def test_return_to_upper_support_needs_a_grounded_observation(self):
        _, blocks, entities, report = self.slope((6.5, 61.125, .5))
        pickup = PickupTarget(blocks, entities.actors, entities.get(91), entities.get, (0, 66, 0), True, None)
        rules, descent = pickup.route_bounds(NavigationRules(), pickup.anchor())
        self.assertTrue(descent)
        report(4.5, 66.125, 4.5, False)
        self.assertIsNone(pickup.anchor())
        report(4.5, 66.125, 4.5)
        self.assertEqual(pickup.anchor(), (4.5, 66.125, 4.5))
        self.assertEqual(pickup.route_bounds(rules, pickup.anchor()), (rules, False))
        self.assertEqual(rules.vertical_radius, 5)

    async def test_item_lands_below_after_direction_replans_with_original_budget(self):
        for version in (2225, 2259):
            with self.subTest(version=version):
                await self.replan_after_input(version)

    async def replan_after_input(self, version):
        movement, blocks, entities, report = self.slope((4.5, 66.125, 4.5), version=version)
        original = entities.get(91)
        plans, frames, moves = [], [], []

        def guard(view):
            if view.phase == "adopted":
                plans.append(view.plan)
                frames.append(view.frames)
                return len(plans) < 2
            return True

        async def send(packet, before_send=None):
            if before_send:
                before_send()
            if (packet.move.x or packet.move.y) and not moves:
                moves.append(packet.client_tick)
                report(6.5, 61.125, .5)

        with patch.object(movement, "_send_typed_input", side_effect=send):
            with self.assertRaisesRegex(RuntimeError, "pickup route refused") as caught:
                await collect_observed_drop(entities, movement, 91, 1, ticks=120,
                                            timeout=4, blocks=blocks, route_guard=guard)
        progress = caught.exception.pickup_progress
        self.assertTrue(moves)
        self.assertTrue(original.same_actor(entities.get(91)))
        self.assertIsNone(progress.take)
        self.assertGreater(progress.charged_ticks, 0)
        self.assertLessEqual(progress.charged_ticks, 120)
        self.assertEqual(len(plans), 2, plans)
        self.assertEqual(plans[0].rules.vertical_radius, NavigationRules().vertical_radius)
        self.assertGreater(frames[1], 0)
        self.assertEqual(plans[1].rules.vertical_radius, 5)
        self.assertEqual(plans[1].endpoint[1], 61)

    async def test_observed_item_five_levels_below_is_inside_first_search(self):
        for falling in (False, True):
            with self.subTest(falling=falling):
                await self.observe_route(falling)

    async def observe_route(self, falling):
        y = 65.125 if falling else 61.125
        movement, blocks, entities, report = self.slope((6.5, y, .5), grounded=not falling)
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
            report(6.5, 61.125, .5)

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
