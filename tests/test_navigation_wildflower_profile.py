"""Grounded +X contact with stock wildflowers from matched ordinary walks."""

import asyncio
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_terrain import TerrainFit, dry_calibrated_crossing, fit_roles, fit_standing, standing_box
from endpilot.block_data import _lookup_state_ids
from endpilot.navigation import XZGoal
from test_navigation_dry_contract import _VirtualInputClock, sand_reply
import test_navigation_dry_contract as stock

AIR, GRASS, STONE, DIRT, BEDROCK = 3690217760, 3727763636, 2150698529, 2186211206, 4121722107
START, END = (2, -60, 3), (20, -60, 3)
READY = (2.5, -58.37998962402344, 3.5)
LOOK = (0., 0.)
STATES = tuple(_lookup_state_ids("minecraft:wildflowers",
              {"minecraft:cardinal_direction": direction, "growth": growth})[1]
               for direction in ("north", "east", "south", "west") for growth in range(8))


def plain(owners):
    return {pos: ({-64: BEDROCK, -63: DIRT, -62: DIRT, -61: GRASS}.get(pos[1], AIR), None)
            for pos in owners}


def flowers(arm):
    return {(x, START[1], START[2]): (runtime, None)
            for x, runtime in enumerate(STATES[arm*16:(arm+1)*16], START[0]+1)}


class WildflowerProfiles(TestCase):
    def test_exact_states_only_with_grounded_directed_scope(self):
        roles = standing_box(START, END)
        base = plain(roles.owners)
        point = (3, -60, 3)
        self.assertEqual((len(STATES), len(set(STATES))), (32, 32))
        for runtime in STATES:
            with self.subTest(runtime=runtime):
                rows = base | {point: (runtime, None)}
                scope = dry_calibrated_crossing(START, END, rows)
                self.assertEqual(scope, {point})
                self.assertIs(fit_standing(START, point, rows, _calibrated_feet=scope), TerrainFit.CLEAR)
                self.assertIsNot(fit_standing(point, START, rows, _calibrated_feet=scope), TerrainFit.CLEAR)
                self.assertIsNot(fit_standing(point, point, rows, _calibrated_feet=scope), TerrainFit.CLEAR)
                self.assertIsNot(fit_roles(roles, rows), TerrainFit.CLEAR)
        for arm in (0, 1):
            contacts = flowers(arm)
            rows = base | contacts
            self.assertEqual(dry_calibrated_crossing(START, END, rows), contacts.keys())
            self.assertEqual(dry_calibrated_crossing(START, END, rows | {point: (contacts[point][0], AIR)}),
                             contacts.keys())
            for bad in (
                rows | {START: contacts[point]}, rows | {END: contacts[point]},
                rows | {(3, -61, 3): (STONE, None)}, rows | {(20, -61, 3): (STONE, None)},
                rows | {point: (contacts[point][0], STONE)}, rows | {point: (contacts[point][0], 1)},
                rows | {(3,-59,3): contacts[point]}, rows | {(3,-60,4): contacts[point]},
                rows | {point: (1203451821, None), (3,-59,3): (148145250, None)},
                {p:r for p,r in rows.items() if p != (4,-59,3)},
            ):
                self.assertEqual(dry_calibrated_crossing(START, END, bad), frozenset())
            self.assertEqual(dry_calibrated_crossing(END, START, rows), frozenset())
            self.assertEqual(dry_calibrated_crossing(START, (20,-59,3), rows), frozenset())
            self.assertEqual(dry_calibrated_crossing(START, (20,-60,4), rows), frozenset())
            bad = rows | {point: (1, None)}
            bad_scope = dry_calibrated_crossing(START, END, bad)
            self.assertIsNot(fit_standing(START, point, bad, _calibrated_feet=bad_scope), TerrainFit.CLEAR)
            side = (2, -60, 4)
            sideways = plain(standing_box(START, side).owners) | {side: contacts[point]}
            self.assertEqual(dry_calibrated_crossing(START, side, sideways), frozenset())


class WildflowerProfileSession(IsolatedAsyncioTestCase):
    async def test_public_two_actual_state_sequences_match_air_motion(self):
        goal = XZGoal(END[::2])
        for arm, fault in ((0, None), (1, None), (1, "missing"), (1, "wet"), (1, "dirty"), (1, "unknown"), (1, "changed"), (1, "floor_changed")):
            with self.subTest(arm=arm, fault=fault):
                bot, wire, _, _, _ = await stock.OwnedDrySessionContracts.make_bot(
                    self, opening_ready=READY, dynamic_goal=goal.position, dynamic_columns=((0,0),(1,0)),
                    public_experimental=True)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                plan = DryActionPlan.from_opening(READY, LOOK, goal)
                self.assertFalse(plan.stages)
                self.assertEqual((len(plan.read_stages[0].query.owners), plan.query.keys),
                                 (567, ((0,-4,0),(1,-4,0))))
                materials = plain(plan.query.owners)
                contacts = flowers(arm)
                air = plan.compile(p, p.encode(sand_reply(p, plan, depth=1,
                                   plants={pos:r[0] for pos,r in materials.items()})))
                all_rows = materials | contacts
                if fault == "unknown":
                    all_rows[(3,-60,3)] = (1, None)
                response = sand_reply(p, plan, depth=1, plants={pos:r[0] for pos,r in all_rows.items()},
                                      actor=(3,-60,3) if fault=="missing" else None,
                                      wet=(3,-60,3) if fault=="wet" else None)
                observed = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: observed.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        if fault == "dirty":
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=-60,z=3),runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertTrue(contacts.keys() <= driver._watched_owners)
                        if fault in ("changed", "floor_changed") and packet.client_tick == 1:
                            y, runtime = (-60, AIR) if fault == "changed" else (-61, DIRT)
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=3,y=y,z=3),runtime_id=runtime))
                            await observed.wait()

                wire.on_send = on_send
                clock = _VirtualInputClock()
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, ticks=160, timeout=20)
                inputs = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                expected = 93 if fault is None else 1 if fault in ("changed", "floor_changed") else 0
                self.assertEqual((result.status,result.frames,result.stand_position), ("unknown",expected,None))
                self.assertEqual([p.encode(q) for q in inputs],
                                 [p.encode(f.packet(p,i)) for i,f in enumerate(air[1][:expected],1)])
                self.assertEqual(sum(type(q) is b.SubChunkRequestPacket for q in wire.sent),1)
                if fault is None:
                    self.assertEqual(result.reason,"effect_unobserved")
                elif fault in ("changed", "floor_changed"):
                    self.assertEqual(result.reason,"terrain_cell_changed")
                else:
                    self.assertNotEqual(result.reason,"effect_unobserved")
                await bot.close()
