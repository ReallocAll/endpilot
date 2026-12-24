"""Synthetic open portal, ordinary rise and upper turn on one original cut."""
from hashlib import sha256
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot import XZGoal
from endpilot._navigation_corridor import _open_leaf, _settled_rise_lane
from endpilot._navigation_dry_action import DryActionPlan
from endpilot._navigation_motion import NoDryMotion
from endpilot._navigation_plan import DryWorkBudget, NoDryRoute
from endpilot.protocol import Protocol

import test_navigation_dry_contract as stock
from test_navigation_open_door_corridor import door_reply
from test_navigation_waypoint_shapes import _stock, spruce


READY = (.5, -58.37998962402344, .5)
LOOK = (0., 0.)
GOAL = XZGoal((1, 6))
DOOR = (0, -60, 2)
UPPER = (0, -59, 2)
LANDING_SUPPORT = (0, -60, 4)


def fixture(plan):
    # A synthetic reconstruction of the controlled layout, not captured
    # terrain. Retain its ordinary portal lintel, jambs and full upper floor.
    rows = {pos: _stock("grass_block" if pos[1] == -61 else "stone" if pos[1] < -61 else "air")
            for pos in plan.corridor_query.owners}
    for lo, hi in (((-2,-60,2),(-2,-56,7)), ((2,-60,2),(2,-56,7)),
                   ((-1,-60,7),(1,-56,7)), ((-1,-60,2),(-1,-56,2)),
                   ((1,-60,2),(1,-56,2)), ((0,-58,2),(0,-56,2)), ((-2,-55,2),(2,-55,7))):
        for x in range(lo[0], hi[0] + 1):
            for y in range(lo[1], hi[1] + 1):
                for z in range(lo[2], hi[2] + 1):
                    rows[x,y,z] = _stock("stone")
    door = {DOOR: spruce("east", True, False, False), UPPER: spruce("east", True, False, True)}
    upper = {(x,-60,z): _stock("stone") for x in range(-1,2) for z in range(4,7)}
    return rows, door, upper


class PassageRiseGeometry(TestCase):
    def test_complete_halo_pair_needs_horizontal_separation(self):
        p = Protocol(2225)
        plan = DryActionPlan.from_opening(READY, LOOK, GOAL)
        rows, door, upper = fixture(plan)
        view = plan.corridor_query.decode_explicit_dry(p, p.encode(
            door_reply(p, plan, plants=rows | door | upper)))
        pair = _open_leaf(view, DOOR, 0, False)[1]
        lip, landing = (0,-60,3), (0,-59,4)
        with self.assertRaisesRegex(NoDryMotion, "passage_rise_shape_contact"):
            _settled_rise_lane(view, lip, landing, (.5, 3.30), (pair,))
        _, owners = _settled_rise_lane(view, lip, landing, (.5, 3.4879071988587143), (pair,))
        self.assertTrue({DOOR, UPPER, LANDING_SUPPORT} <= owners)

    def test_original_single_phases_keep_their_encoded_input(self):
        p = Protocol(2225)
        plan = DryActionPlan.from_opening(READY, LOOK, GOAL)
        rows, door, upper = fixture(plan)
        _, walk = plan.compile_open_corridor(
            p, p.encode(door_reply(p, plan, plants=rows | door)),
            max_frames=160, dirty=frozenset(), work_budget=DryWorkBudget())
        _, rise = plan.compile(p, p.encode(door_reply(p, plan, plants=rows | upper)))
        for frames, count, digest in (
            (walk, 48, "8f44591ff33f8847e516ecc286d1bd070b8bd2e289ca32e5710d9569789c2781"),
            (rise, 62, "434a29aa2dccbdcff658494c90e623eea57c738fa7618237905a833e0e6d8a11"),
        ):
            self.assertEqual(len(frames), count)
            self.assertEqual(sha256(b"".join(p.encode(f.packet(p, i)).body
                                             for i, f in enumerate(frames, 1))).hexdigest(), digest)


class PassageRiseSession(IsolatedAsyncioTestCase):
    async def test_one_original_owner_through_a_portal_and_settled_rise(self):
        plan = DryActionPlan.from_opening(READY, LOOK, GOAL)
        columns = tuple(sorted({(x,z) for x,_,z in plan.query.keys}))
        for mode in ("pass", "closed", "missing_half", "wet", "dirty_before", "dirty_during", "budget",
                     "base_equal", "base_reverse", "base_air", "base_secondary", "base_duplicate",
                     "base_actor", "base_dirty", "base_unproved", "support_equal", "door_changed"):
            with self.subTest(mode=mode):
                bot, wire, _, _, goal = await stock.OwnedDrySessionContracts.make_bot(
                    self, dynamic_goal=GOAL.position, dynamic_columns=columns,
                    opening_ready=READY, place_registry=True, public_experimental=True)
                p, b = bot.protocol, bot.protocol.binding
                d = bot._owned_dry_session
                rows, door, upper = fixture(plan)
                plants = rows | door | upper
                if mode == "closed":
                    plants[DOOR] = spruce("east", False, False, False)
                elif mode == "missing_half":
                    plants[UPPER] = _stock("air")
                redundant = (2,-61,5)
                if mode == "base_reverse":
                    plants[redundant] = _stock("dirt")
                elif mode == "base_unproved":
                    plants[redundant] = _stock("air")
                raw = p.encode(door_reply(p, plan, plants=plants, wet=UPPER if mode == "wet" else None))
                continuing = mode in ("pass", "base_equal", "base_reverse")
                if continuing:
                    route, expected = plan.compile_open_corridor(p, raw, max_frames=160,
                        dirty=frozenset(), work_budget=DryWorkBudget(), rise=True)
                    self.assertNotIn(redundant, route.dependencies)
                if mode == "pass":
                    with self.assertRaisesRegex(NoDryRoute, "goal_stance_blocked_in_window"):
                        plan.compile(p, raw)
                owner, reader = bot.packets._input_owner, bot.packets._reader_task
                requests, inputs = [], []
                edit = b.UpdateBlockPacket(pos=b.BlockPos(x=0, y=-60, z=4), runtime_id=_stock("air"))
                def position(cell):
                    return b.BlockPos(x=cell[0], y=cell[1], z=cell[2])

                new = _stock("grass_block" if mode == "base_reverse" else "air" if mode == "base_air" else "dirt")
                base_edit = b.UpdateBlockPacket(pos=position(redundant), runtime_id=new)
                if mode == "base_secondary":
                    base_edit = b.UpdateBlockPacket(pos=position(redundant), runtime_id=new, layer=1)
                elif mode in ("base_duplicate", "base_actor"):
                    member = b.UpdateSubChunkNetworkBlockInfo(pos=position(redundant), runtime_id=new,
                        **({"entity_unique_id":9} if mode == "base_actor" else {}))
                    base_edit = b.UpdateSubChunkBlocksPacket(sub_chunk_block_position=position((0,-64,0)),
                        blocks_changed=b.UpdateSubChunkBlocksChangedInfo(
                            standards=[member, member] if mode == "base_duplicate" else [member], extras=[]))
                elif mode == "support_equal":
                    base_edit = b.UpdateBlockPacket(pos=position((0,-61,3)), runtime_id=_stock("dirt"))
                elif mode == "door_changed":
                    base_edit = b.UpdateBlockPacket(pos=position(DOOR), runtime_id=spruce("east",False,False,False))

                async def send(packet):
                    if type(packet) is b.SubChunkRequestPacket:
                        requests.append(p.encode(packet))
                        if mode == "dirty_before":
                            wire.emit(edit)
                        elif mode == "base_dirty":
                            wire.emit(base_edit)
                        wire.emit_raw(raw)
                    elif type(packet) is b.PlayerAuthInputPacket:
                        inputs.append(packet)
                        self.assertIs(bot.packets._input_owner, owner)
                        self.assertIs(bot.packets._reader_task, reader)
                        self.assertEqual(d._registered_owners, plan.corridor_query.owners)
                        self.assertTrue({DOOR, UPPER, LANDING_SUPPORT} <= d._watched_owners <= d._registered_owners)
                        if (mode.startswith("base_") or mode in ("support_equal", "door_changed")) and len(inputs) == 20:
                            wire.emit(base_edit)
                        if mode == "dirty_during" and len(inputs) == 29:
                            wire.emit(edit)
                wire.on_send = send
                clock = stock._VirtualInputClock()
                with (patch.object(bot._session, "clock", clock),
                      patch("endpilot._navigation_owned_session.perf_counter_ns", new=clock.now),
                      patch("endpilot._navigation_owned_session.sleep", new=clock.sleep)):
                    result = await bot.navigate(goal, ticks=72 if mode == "budget" else 160, timeout=20)
                self.assertEqual(requests, [p.encode(plan.corridor_query.packet(p))])
                count = (73 if continuing else 29 if mode == "dirty_during"
                         else 20 if mode in ("base_air","base_secondary","base_duplicate","base_actor",
                                             "base_unproved","support_equal","door_changed") else 0)
                self.assertEqual(len(inputs), count, result)
                if continuing:
                    self.assertEqual([p.encode(packet) for packet in inputs],
                                     [p.encode(frame.packet(p,i)) for i,frame in enumerate(expected,1)])
                self.assertIsNone(result.stand_position)
                if continuing:
                    self.assertEqual(result.reason, "effect_unobserved")
                    self.assertEqual(result.frames, 73)
                    self.assertEqual(tuple(i.client_tick for i in inputs), tuple(range(1, 74)))
                    self.assertEqual([n for n, i in enumerate(inputs, 1)
                                      if b.PlayerAuthInputPacket.InputData.START_JUMPING in i.input_data], [36])
                    self.assertAlmostEqual(inputs[-1].pos.x, 1.47466075)
                    self.assertAlmostEqual(inputs[-1].pos.y, -57.38, places=5)
                    self.assertAlmostEqual(inputs[-1].pos.z, 6.54574394)
                    self.assertEqual((inputs[-1].move.x, inputs[-1].move.y), (0., 0.))
                else:
                    self.assertNotEqual(result.reason, "effect_unobserved")
                await bot.close()
