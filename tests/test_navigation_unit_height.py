"""Exact signed dry height actions and refusal before input is admitted."""

from math import hypot
from struct import pack
from unittest import TestCase

from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import NoDryMotion, compile_dry_motion, opening_reverse
from endpilot._navigation_plan import DryRoute, DryWorkBudget, NoDryRoute, dry_route_candidates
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


def _terrain_reply(protocol, plan, solids, *, actor=None):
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
        if actor is not None and tuple(v >> 4 for v in actor) == key:
            from bedrock_protocol import nbt
            packet = b.BlockActorDataPacket(pos=b.BlockPos(x=0, y=0, z=0), data=nbt.CompoundTag({
                "id": nbt.StringTag("FlowerPot"),
                **{axis: nbt.IntTag(v) for axis, v in zip("xyz", actor, strict=True)},
            }))
            body += b.encode(packet)[3:]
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
            DryActionPlan.from_opening(ready, (0., 0.), FootGoal((5, 64, 9)))
        # XZ keeps its original same-height read scope and cannot speculate
        # on a nonlevel endpoint solely because a block occupies its feet.
        level = DryActionPlan.from_opening(ready, (0., 0.), XZGoal((5, 8)))
        self.assertEqual(level.query.keys, ((0, 3, 0),))
        self.assertEqual(level.target, (5, 61, 8))


    def _terrace(self, heights):
        cells = tuple((0, y, z) for z, y in enumerate(heights))
        ready = (.5, heights[0] + 1.62001037597656, .5)
        plan = DryActionPlan.from_opening(ready, (0., 0.), FootGoal(cells[-1]))
        solids = {(0, y, z) for z, top in enumerate(heights) for y in range(min(heights) - 1, top)}
        reply = self.protocol.encode(_terrain_reply(self.protocol, plan, solids))
        return cells, plan, reply

    def test_composed_height_phases_share_one_pinned_route(self):
        fixtures = (
            ((70, 70, 71, 71, 70, 70, 70), 62, (1, -1), ((3, 2),)),
            ((70, 70, 69, 69, 69, 70, 70), 62, (1, -1), ((1, 2),)),
            ((70, 70, 71, 71, 72, 72, 72), 68, (1, -1, 1, -1), ()),
            ((70, 70, 69, 69, 69, 68, 68, 68), 61, (), ((1, 2), (4, 2))),
        )
        for heights, count, jump_edges, runouts in fixtures:
            with self.subTest(heights=heights):
                cells, plan, reply = self._terrace(heights)
                route, frames = plan.compile(self.protocol, reply)
                self.assertEqual((route.cells, route.proved_drop_runouts), (cells, runouts))
                self.assertEqual((len(frames), tuple(f.jump_edge for f in frames if f.jump_edge)),
                                 (count, jump_edges))
                self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0., 0., 0.)))
                self.assertAlmostEqual(frames[-1].position[1], heights[-1] + 1.62, places=4)
                self.assertLessEqual(abs(frames[-1].position[2] - len(cells) + .5), .12)
                if heights[0] == heights[-1]:
                    # Keep the ordinary XZ planning/fallback priority, then
                    # reuse its registered height band for the same endpoint.
                    level = DryActionPlan.from_opening(plan.ready, plan.look, XZGoal(cells[-1][::2]))
                    self.assertEqual(self.protocol.encode(level.query.packet(self.protocol)),
                                     self.protocol.encode(plan.query.packet(self.protocol)))
                    base = level.read_stages[0].required_owners
                    self.assertLess(base, plan.query.owners)
                    budget = DryWorkBudget()
                    with self.assertRaises(NoDryRoute) as refused:
                        level.compile(self.protocol, reply, work_budget=budget)
                    attempts = refused.exception.composed_level_attempts
                    self.assertEqual(level.compile_composed_level(
                        self.protocol, reply, max_frames=160, dirty=frozenset(),
                        work_budget=budget, max_attempts=attempts), (route, frames))
                    needed = level.single_dependencies(route)
                    self.assertTrue(base < needed <= level.query.owners)
                    critical = min(needed - base)
                    solids = {(0, y, z) for z, top in enumerate(heights)
                              for y in range(min(heights) - 1, top)}
                    missing = self.protocol.encode(_terrain_reply(self.protocol, level, solids, actor=critical))
                    for raw, dirty, limit in ((reply, frozenset((critical,)), 160),
                                              (missing, frozenset(), 160),
                                              (reply, frozenset(), count - 1)):
                        with self.subTest(dirty=dirty, limit=limit), self.assertRaises(ValueError):
                            level.compile_composed_level(
                                self.protocol, raw, max_frames=limit, dirty=dirty,
                                work_budget=DryWorkBudget(), max_attempts=attempts)
                    with self.assertRaisesRegex(NoDryRoute, "planning_budget"):
                        level.compile_composed_level(
                            self.protocol, reply, max_frames=160, dirty=frozenset(),
                            work_budget=DryWorkBudget(0), max_attempts=attempts)
                with self.assertRaisesRegex(NoDryMotion, "input_budget"):
                    plan.compile(self.protocol, reply, max_frames=count - 1)

    def test_composed_route_never_borrows_runout_or_new_height_scope(self):
        # Remove a required owner from the second rise's peak or second
        # drop's runway, leaving both end stances and the first action intact.
        for heights, missing in (
            ((70, 70, 71, 71, 72, 72, 72), (0, 74, 3)),
            ((70, 70, 69, 69, 69, 68, 68, 68), (0, 67, 6)),
        ):
            with self.subTest(missing=missing):
                _, plan, reply = self._terrace(heights)
                rows = dict(plan.query.decode(self.protocol, reply))
                del rows[missing]
                with self.assertRaisesRegex(NoDryRoute, "geometry_unproven"):
                    tuple(dry_route_candidates(rows, plan.start, plan.target, plan.bounds,
                                               excluded_heading=opening_reverse(plan.look),
                                               height_bounds=plan.height_bounds))

        # The second event cannot launch directly from a landing or consume
        # a preceding two-cell drop macro as its fresh flat runway.
        for heights in ((70, 70, 71, 72, 72, 72), (70, 70, 69, 69, 68, 68, 68)):
            with self.subTest(heights=heights):
                _, plan, reply = self._terrace(heights)
                with self.assertRaises(NoDryRoute):
                    plan.compile(self.protocol, reply)

        cells, plan, _ = self._terrace((70, 70, 71, 71, 70, 70, 70))
        for bogus in ((), ((3, 3),)):
            with self.subTest(runout=bogus), self.assertRaisesRegex(NoDryMotion, "drop runout"):
                compile_dry_motion(DryRoute(cells, bogus), plan.ready, plan.look)

        # A second-height displacement must not authorize a new signed
        # section that the original first-unit query did not include.
        for ready, goal in (((.5, 77.62001037597656, .5), (0, 78, 6)),
                            ((.5, 67.62001037597656, .5), (0, 64, 7))):
            with self.subTest(ready=ready), self.assertRaisesRegex(NoDryRoute, "unsupported_goal_height_scope"):
                DryActionPlan.from_opening(ready, (0., 0.), FootGoal(goal))

    def test_xz_same_signed_reply_selects_only_proved_nonlevel_target(self):
        for heights, expected in (((70,) * 8, 43), ((70, 70, 69, 69, 69, 68, 68, 68), 61),
                                  ((70, 70, 71, 71, 72, 72, 72), 68)):
            cells, exact, _ = self._terrace(heights)
            plan = DryActionPlan.from_opening(exact.ready, exact.look, XZGoal(cells[-1][::2]))
            solids = {(0, y, z) for z, top in enumerate(heights) for y in range(min(heights) - 1, top)}
            base = plan.read_stages[0].base_query
            self.assertEqual(self.protocol.encode(plan.query.packet(self.protocol)),
                             self.protocol.encode(base.packet(self.protocol)))
            self.assertLessEqual(len(plan.query.owners), 4096)
            raw = self.protocol.encode(_terrain_reply(self.protocol, plan, solids))
            route, frames = plan.compile(self.protocol, raw)
            self.assertEqual((route.cells, len(frames)), (cells, expected))
            self.assertEqual((frames[-1].effort, frames[-1].delta), (0., (0., 0., 0.)))
            self.assertAlmostEqual(frames[-1].position[1], heights[-1] + 1.62, places=4)
            if heights[0] == heights[-1]:
                self.assertEqual(plan.compile(self.protocol, raw, dirty=plan.query.owners - base.owners),
                                 (route, frames))
            else:
                needed = plan.single_dependencies(route)
                self.assertTrue(base.owners < needed <= plan.query.owners)
                with self.assertRaises(NoDryRoute):
                    plan.compile(self.protocol, raw, dirty=frozenset((min(needed - base.owners),)))
                with self.assertRaises(ValueError):
                    plan.compile(self.protocol, raw, max_frames=expected - 1)
                # Missing original registered owner (actor payload) is not air.
                missing = min(needed - base.owners)
                with self.assertRaises(NoDryRoute):
                    plan.compile(self.protocol, self.protocol.encode(
                        _terrain_reply(self.protocol, plan, solids, actor=missing)))
                # Remove an actual supporting owner on the lower/higher route.
                broken = solids - {(0, heights[-1] - 1, len(heights) - 1)}
                with self.assertRaises(NoDryRoute):
                    plan.compile(self.protocol, self.protocol.encode(_terrain_reply(self.protocol, plan, broken)))

        # No new signed key just to see the higher target.
        cells, exact, _ = self._terrace((77, 77, 78, 78))
        plan = DryActionPlan.from_opening(exact.ready, exact.look, XZGoal(cells[-1][::2]))
        self.assertEqual(plan.query.keys, plan.read_stages[0].base_query.keys)
        solids = {(0, y, z) for z, top in enumerate((77, 77, 78, 78)) for y in range(76, top)}
        with self.assertRaises(NoDryRoute):
            plan.compile(self.protocol, self.protocol.encode(_terrain_reply(self.protocol, plan, solids)))
