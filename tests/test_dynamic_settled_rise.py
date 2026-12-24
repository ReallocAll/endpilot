"""Existing settled rise motion at the ordinary initial dynamic cut."""

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot._navigation_frontier import initial_frontier, propose_frontier
from endpilot._navigation_motion import NoDryMotion, compile_dry_motion
from endpilot.navigation import NearXZGoal
from test_navigation_dry_contract import _VirtualInputClock
from test_navigation_unit_height import _terrain_reply
import test_navigation_dry_contract as stock


READY = (5.5, 70.62001037597656, 16.5)
LOOK = (0., 0.)
GOAL = NearXZGoal((7, 33), 1)
AIR = 3690217760


def stone(pos, first=22, second=26):
    x, y, z = pos
    if (x == 5 and 16 <= z <= 18) or (x == 6 and z == 18):
        return y <= 68
    if x == 7 and 18 <= z <= 47:
        return y <= (68 if z < first else 69 if z < second else 70)
    return False


class DynamicSettledRise(IsolatedAsyncioTestCase):
    async def test_public_original_dynamic_settled_profile(self):
        for fault in (None, "missing", "dirty", "unpublished", "budget", "changed",
                      "turning_lip", "miss", "reentry", "incumbent"):
            with self.subTest(fault=fault):
                bot, wire, _, _, _ = await stock.OwnedDrySessionContracts.make_bot(
                    self, dynamic_goal=GOAL.position, dynamic_columns=((0, 0), (0, 1)) if fault == "unpublished"
                    else ((0, 0), (0, 1), (0, 2)), near_goal=GOAL, opening_ready=READY, public_experimental=True)
                p, b = bot.protocol, bot.protocol.binding
                driver = bot._owned_dry_session
                cut = initial_frontier(READY, LOOK, GOAL)
                self.assertEqual((cut.query.keys, len(cut.query.owners)), (((0, 4, 0), (0, 4, 1)), 1326))
                requests, proposals = [], []
                first, second = {
                    "turning_lip": (19, 26), "miss": (21, 27), "reentry": (20, 23),
                    "incumbent": (20, 24),
                }.get(fault, (22, 26))
                seen = asyncio.Event()
                bot.packets.subscribe_raw(lambda raw: seen.set() if raw.packet_id == b.UpdateBlockPacket.ID else None)

                async def on_send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        q = driver._query
                        requests.append(q)
                        solids = {pos for pos in q.owners if stone(pos, first, second)}
                        response = _terrain_reply(p, SimpleNamespace(query=q), solids,
                                                  actor=(7, 69, 24) if fault == "missing" else None)
                        if fault == "dirty" and len(requests) == 1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=7, y=69, z=24), runtime_id=AIR))
                        wire.emit(response)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        self.assertIn((7, 69, 24), driver._watched_owners)
                        if fault == "changed" and packet.client_tick == 1:
                            wire.emit(b.UpdateBlockPacket(pos=b.BlockPos(x=7, y=69, z=24), runtime_id=AIR))
                            await seen.wait()

                def propose(*args, **kwargs):
                    proposal = propose_frontier(*args, **kwargs)
                    proposals.append(proposal)
                    return proposal

                wire.on_send = on_send
                clock = _VirtualInputClock()
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep),
                      patch("endpilot._navigation_owned_session.propose_frontier", new=propose)):
                    result = await bot.navigate(GOAL, ticks=133 if fault == "budget" else 160, timeout=20)
                frames = [q for q in wire.sent if type(q) is b.PlayerAuthInputPacket]
                self.assertEqual((result.status, result.frames, result.stand_position), ("unknown", len(frames), None))
                if fault is None:
                    self.assertEqual((result.reason, len(frames), len(requests), len(proposals)),
                                     ("effect_unobserved", 154, 2, 1))
                elif fault == "incumbent":
                    self.assertEqual((result.reason, len(frames), len(requests), len(proposals)),
                                     ("effect_unobserved", 142, 2, 1))
                elif fault == "changed":
                    self.assertEqual((result.reason, len(frames), len(requests), len(proposals)),
                                     ("terrain_cell_changed", 1, 1, 1))
                else:
                    self.assertEqual((len(frames), len(requests)), (0, 1))
                    self.assertNotEqual(result.reason, "effect_unobserved")
                if fault in (None, "changed", "incumbent"):
                    prop = proposals[0]
                    head = 121 if fault == "incumbent" else 134
                    self.assertEqual((prop.route.cells[-1], len(prop.frames), prop.next_query.keys, len(prop.next_query.owners)),
                                     ((7, 71, 30), head, ((0, 4, 2),), 896))
                    self.assertEqual([p.encode(q) for q in frames[:head]],
                                     [p.encode(f.packet(p, i)) for i, f in enumerate(prop.frames[:len(frames)], 1)])
                    if fault == "incumbent":
                        # No change to a route that already had a calibrated approach.
                        self.assertEqual(compile_dry_motion(prop.route, READY, LOOK, max_frames=159), prop.frames)
                    else:
                        with self.assertRaisesRegex(NoDryMotion, "no calibrated rise launch"):
                            compile_dry_motion(prop.route, READY, LOOK, max_frames=159)
                        self.assertEqual([i for i, f in enumerate(prop.frames, 1) if f.jump_edge == 1], [58, 94])
                        for frame in prop.frames[49:57]:
                            self.assertEqual((frame.position, frame.delta, frame.effort, frame.jump_edge),
                                             ((7.455966472625732, 70.62001037597656, 21.499359130859375),
                                              (0., 0., 0.), 0., 0))
                    if fault in (None, "incumbent"):
                        self.assertEqual(requests, [cut.query, prop.next_query])
                        self.assertEqual([q.client_tick for q in frames], list(range(1, len(frames)+1)))
                        self.assertAlmostEqual(frames[-1].pos.x, 7.455966, places=4)
                        self.assertAlmostEqual(frames[-1].pos.z, 33.514801 if fault == "incumbent" else 33.479919, places=4)
                        self.assertAlmostEqual(frames[-1].pos.y, 72.62, places=4)
                        self.assertEqual(frames[-1].move.y, 0.)
                        self.assertEqual((frames[-1].pos_delta.x, frames[-1].pos_delta.y, frames[-1].pos_delta.z),
                                         (0., 0., 0.))
                await bot.close()
