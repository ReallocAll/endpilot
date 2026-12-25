"""Exact ordinary flowers in a centered rise and straight departure."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_frontier import _route_owners
from endpilot.navigation import NearXZGoal

import test_navigation_dry_contract as stock
from test_navigation_dry_contract import _VirtualInputClock, sand_reply


AIR, GRASS, STONE = 3690217760, 3727763636, 2150698529
WEST_0, EAST_2, NORTH_0 = 2174370418, 3989556902, 558810419
READY = (.5, 70.62001037597656, .5)


class SettledLandingContracts(IsolatedAsyncioTestCase):
    async def test_centered_rise_matches_air_and_stops_on_changed_contact(self):
        for along_z in (False, True):
            def axis(pos):
                return pos[::-1] if along_z else pos

            goal = NearXZGoal(axis((3, 0, 1))[::2], 1)
            landing = axis((1, 70, 1))
            for plant, fault in ((WEST_0, None), (EAST_2, None), (NORTH_0, None),
                                 (WEST_0, "wet"), (WEST_0, "dirty"),
                                 (WEST_0, "stone_floor"), (WEST_0, "blocked_head"),
                                 (WEST_0, "blocked_exit"), (WEST_0, "changed")):
                with self.subTest(along_z=along_z, plant=plant, fault=fault):
                    bot, wire, plan, _, _ = await stock.OwnedDrySessionContracts.make_bot(
                        self, near_goal=goal, opening_ready=READY, public_experimental=True,
                        unit_columns=((-1, -1), (-1, 0), (0, -1), (0, 0)))
                    self.addAsyncCleanup(bot.close)
                    p, b = bot.protocol, bot.protocol.binding
                    driver = bot._owned_dry_session
                    terrain = {pos: AIR for pos in plan.query.owners}
                    for x, y, z in ((0, 68, 0), (0, 68, 1), *((x, 69, 1) for x in range(1, 5))):
                        terrain[axis((x, y, z))] = GRASS
                        terrain[axis((x, y - 1, z))] = STONE
                    route, model = plan.compile(p, p.encode(sand_reply(p, plan, depth=1, plants=terrain)))
                    deps = _route_owners(route)
                    self.assertEqual(route.cells, tuple(map(axis, (
                        (0, 69, 0), (0, 69, 1), (1, 70, 1), (2, 70, 1), (3, 70, 1)))))
                    self.assertEqual((len(model), len(deps)), (54, 93))
                    self.assertIn(landing, deps)
                    self.assertFalse(route.proved_drop_runouts)
                    terrain[landing] = plant
                    if fault == "stone_floor":
                        terrain[axis((1, 69, 1))] = STONE
                    if fault == "blocked_head":
                        terrain[axis((1, 72, 1))] = STONE
                    if fault == "blocked_exit":
                        terrain[axis((2, 70, 1))] = STONE
                    response = sand_reply(p, plan, depth=1, plants=terrain,
                                          wet=landing if fault == "wet" else None)
                    observed = asyncio.Event()
                    bot.packets.subscribe_raw(
                        lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                    def change_contact():
                        x, y, z = landing
                        wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=x, y=y, z=z), runtime_id=STONE))

                    async def send(packet):
                        if type(packet) is b.SubChunkRequestPacket:
                            self.assertEqual(driver._query, plan.query)
                            if fault == "dirty":
                                change_contact()
                            wire.emit(response)
                        elif type(packet) is b.PlayerAuthInputPacket:
                            self.assertTrue(deps <= driver._registered_owners & driver._watched_owners)
                            if fault == "changed" and packet.client_tick == 1:
                                change_contact()
                                await observed.wait()

                    wire.on_send = send
                    clock = _VirtualInputClock()
                    with (patch.object(bot._session, "clock", clock),
                          patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                          patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                        result = await bot.navigate(goal, ticks=160, timeout=20)
                    inputs = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                    self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent), 1)
                    count = 54 if fault is None and plant != NORTH_0 else 1 if fault == "changed" else 0
                    self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", count, None))
                    self.assertEqual([p.encode(q) for q in inputs],
                                     [p.encode(f.packet(p, i)) for i, f in enumerate(model[:count], 1)])
                    if count:
                        self.assertEqual(result.reason, "effect_unobserved" if count == 54 else "terrain_cell_changed")
