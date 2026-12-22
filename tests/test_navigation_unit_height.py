"""One exact signed dry rise/drop and refusal before any input is admitted."""

from math import hypot
from struct import pack
from unittest import TestCase

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import NoDryMotion, opening_reverse
from endpilot._navigation_plan import NoDryRoute, dry_route_candidates
from endpilot._navigation_sections import UnusableSectionReply
from endpilot.block_data import _lookup_state_ids
from endpilot.navigation import FootGoal, XZGoal
from endpilot.protocol import Protocol


def _signed_varint(value):
    value = value if value < 2**31 else value - 2**32
    value = (value << 1) ^ (value >> 31)
    result = []
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    return bytes(result + [value])


def _terrain_reply(protocol, plan, solids):
    b = protocol.binding
    air = _lookup_state_ids("minecraft:air", {})[1]
    stone = _lookup_state_ids("minecraft:stone", {})[1]
    request = plan.query.packet(protocol)
    entries = []
    for key, offset in zip(plan.query.keys, request.sub_chunk_pos_offsets, strict=True):
        words = [0] * 128
        for x, y, z in solids:
            if (x >> 4, y >> 4, z >> 4) == key:
                bit = ((x & 15) << 8) | ((z & 15) << 4) | (y & 15)
                words[bit >> 5] |= 1 << (bit & 31)
        body = bytes((9, 1, key[1] & 255, 3)) + pack("<128I", *words)
        body += _signed_varint(2) + _signed_varint(air) + _signed_varint(stone)
        entries.append(b.SubChunkPacket.SubChunkPacketData(
            sub_chunk_pos_offset=offset, result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS,
            serialized_sub_chunk=body,
        ))
    return b.SubChunkPacket(center_pos=request.center_pos, sub_chunk_data=entries)


class DryUnitHeightContracts(TestCase):
    def setUp(self):
        self.protocol = Protocol(2225)

    def test_unit_height_exact_reply_supports_turns_and_neutral_stop(self):
        fixtures = (
            (((5, 61, 6), (5, 61, 7), (5, 62, 8), (6, 62, 8)), 39, (1, -1), None),
            (((5, 65, 6), (5, 65, 7), (5, 64, 8), (5, 64, 9), (6, 64, 9)), 38, (), 2),
        )
        for cells, count, jump_edges, runout in fixtures:
            with self.subTest(cells=cells):
                x, y, z = cells[0]
                xf, yf, zf = cells[-1]
                ready = x + .5, y + 1.62001037597656, z + .5
                goal = FootGoal(cells[-1])
                plan = DryActionPlan.from_opening(ready, (0., 0.), goal)
                # Both cases must register a second signed Y section before read.
                self.assertEqual(plan.query.keys, ((0, 3, 0), (0, 4, 0)))
                solids = {(a, b - 1, c) for a, b, c in cells}
                reply = _terrain_reply(self.protocol, plan, solids)
                raw = self.protocol.encode(reply)
                route, frames = plan.compile(self.protocol, raw)
                self.assertEqual((route.cells, route.proved_drop_runout), (cells, runout))
                self.assertEqual((len(frames), tuple(f.jump_edge for f in frames if f.jump_edge)),
                                 (count, jump_edges))
                self.assertTrue(all(not f.effort for f in frames[:4]))
                self.assertTrue(any(f.look[1] == -90. and f.effort for f in frames))
                self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0., 0., 0.)))
                self.assertAlmostEqual(frames[-1].position[1], yf + 1.62, places=4)
                self.assertLessEqual(hypot(frames[-1].position[0] - xf - .5,
                                           frames[-1].position[2] - zf - .5), .12)
                with self.assertRaisesRegex(NoDryMotion, "input_budget"):
                    plan.compile(self.protocol, raw, max_frames=7)
                reply.sub_chunk_data = reply.sub_chunk_data[:-1]
                with self.assertRaises(UnusableSectionReply):
                    plan.compile(self.protocol, self.protocol.encode(reply))

    def test_rise_roof_and_drop_runway_are_required_not_just_endpoints(self):
        rise = ((5, 61, 6), (5, 61, 7), (5, 62, 8), (6, 62, 8))
        drop = ((5, 65, 6), (5, 65, 7), (5, 64, 8), (5, 64, 9), (6, 64, 9))
        for cells, missing, blocked in (
            (rise, (5, 64, 7), (5, 64, 7)),
            (drop, (5, 63, 9), (5, 65, 9)),
        ):
            with self.subTest(cells=cells):
                x, y, z = cells[0]
                ready = x + .5, y + 1.62001037597656, z + .5
                plan = DryActionPlan.from_opening(ready, (0., 0.), FootGoal(cells[-1]))
                solids = {(a, b - 1, c) for a, b, c in cells}
                reply = _terrain_reply(self.protocol, plan, solids)
                rows = dict(plan.query.decode(self.protocol, self.protocol.encode(reply)))
                del rows[missing]
                with self.assertRaisesRegex(NoDryRoute, "geometry_unproven"):
                    tuple(dry_route_candidates(rows, plan.start, plan.target, plan.bounds,
                                               excluded_heading=opening_reverse(plan.look)))
                obstruction = _terrain_reply(self.protocol, plan, solids | {blocked})
                with self.assertRaises(NoDryRoute):
                    plan.compile(self.protocol, self.protocol.encode(obstruction))
        # A rise directly off the initial cell lacks the proved lower runup.
        ready = (5.5, 62.62001037597656, 7.5)
        plan = DryActionPlan.from_opening(ready, (0., 0.), FootGoal((5, 62, 8)))
        reply = _terrain_reply(self.protocol, plan, {(5, 60, 7), (5, 61, 8)})
        with self.assertRaises(NoDryRoute):
            plan.compile(self.protocol, self.protocol.encode(reply))
        with self.assertRaisesRegex(NoDryRoute, "unsupported_goal_height"):
            DryActionPlan.from_opening(ready, (0., 0.), FootGoal((5, 63, 9)))
        # XZ keeps its original same-height read scope and cannot speculate
        # on a nonlevel endpoint solely because a block occupies its feet.
        level = DryActionPlan.from_opening(ready, (0., 0.), XZGoal((5, 8)))
        self.assertEqual(level.query.keys, ((0, 3, 0),))
        self.assertEqual(level.target, (5, 61, 8))
