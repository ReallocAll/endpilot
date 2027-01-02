"""Active braking on an ordinary dry-to-ice approach."""
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from endpilot import AnyGoal, Client, FootGoal, NearXZGoal
from endpilot.block_data import _hashes_for_name
from endpilot._route_ordinary import OrdinaryCrossing
from endpilot._route_tread import TreadCrossing
from endpilot.simulation import _capture_pose, _ice_braking_speed, _ICE_ACCELERATION, _ICE_RETENTION
import test_public_wire_receipts as core
from native_ground import RULES, RegionNativeModel, put_block


class IceProjection(TestCase):
    def test_equal_pose_does_not_hide_replaced_support(self):
        _, blocks = RegionNativeModel().fixture(2225)
        ice, = _hashes_for_name("minecraft:ice", protocol=2225)

        def capture():
            return _capture_pose(blocks, (.5, 66., .5), (.6, 1.8), 0.,
                                 ordinary=True, allow_ice=True)

        dry = capture()
        self.assertTrue(OrdinaryCrossing.matches(dry, capture()))
        put_block(blocks, (0, 65, 0, 0), ice)
        frozen = capture()
        self.assertTrue(OrdinaryCrossing.matches(frozen, capture()))
        self.assertFalse(OrdinaryCrossing.matches(dry, frozen))
        self.assertFalse(OrdinaryCrossing.matches(frozen, dry))


    def test_full_opposing_input_stops_at_the_requested_distance(self):
        for distance in (0., .01, .1, .5, 1., 2.2, 18.):
            step = _ice_braking_speed(distance)
            covered = 0.
            while step > 0:
                covered += step
                step = step * _ICE_RETENTION - _ICE_ACCELERATION
            self.assertAlmostEqual(covered, distance)
        for invalid in (float("nan"), float("inf"), -1.):
            with self.assertRaises(ValueError):
                _ice_braking_speed(invalid)


class IceReplay(IsolatedAsyncioTestCase):
    bot, peer, connect = core.CoreContracts.bot, core.CoreContracts.peer, core.CoreContracts.connect
    task, applied = core.CoreContracts.task, core.CoreContracts.applied
    play, block, slot = core.CoreContracts.play, core.CoreContracts.block, core.CoreContracts.slot

    async def test_prepared_descent_replays_with_ice_on_either_bank(self):
        for protocol in (2193, 2225, 2259):
            for upper, lower in (("ice", "stone"), ("stone", "packed_ice"), ("packed_ice", "ice")):
                with self.subTest(protocol=protocol, upper=upper, lower=lower):
                    with patch("endpilot.login.matches_vanilla_palette", return_value=True):
                        bot, wire = await self.play(protocol=protocol)
                    self.addAsyncCleanup(bot.close)
                    stone, start, landing, grass, air = (
                        _hashes_for_name("minecraft:" + name, protocol=protocol)[0]
                        for name in ("stone", upper, lower, "grass_block", "air"))
                    await self.applied(bot, wire,
                        *(self.block((x,y,z), stone if y <= 98 and not layer else air, layer=layer)
                          for x in range(-5,2) for z in range(7) for y in range(97,104) for layer in (0,1)),
                        self.block((-3,99,3), start), self.block((-2,98,3), landing),
                        self.block((-2,99,3), grass))
                    rules = replace(RULES, vertical_radius=2, search_radius=4, max_digs=1,
                                    dig_blocks=("minecraft:grass_block",), edit_policy="adjacent")
                    attempt = bot.navigation_attempt(rules=rules, ticks=80, timeout=5)
                    proposal = await attempt.prepare(FootGoal((-2, 99, 3)))
                    self.assertTrue(proposal.can_execute_with_edits, proposal)
                    plans = []
                    result = await attempt.execute(proposal, allow_edits=True, on_plan=plans.append,
                                                   route_guard=lambda view: view.phase != "adopted")
                    if protocol == 2193:
                        self.assertEqual(result.reason, "prepared_route_invalid")
                        self.assertFalse(result.input_attempted)
                        self.assertEqual(plans, [])
                        continue
                    self.assertEqual(result.status, "stopped", result)
                    self.assertFalse(result.input_attempted)
                    self.assertEqual([p.edits for p in plans], [proposal.plan.edits])
                    self.assertTrue(plans[0].reused)


class IceArrival(IsolatedAsyncioTestCase):
    async def test_descent_profiles_follow_each_bank_independently(self):
        for protocol in (2225, 2259):
            for upper, lower in (("packed_ice", "stone"), ("stone", "ice"), ("ice", "packed_ice")):
                with self.subTest(protocol=protocol, upper=upper, lower=lower):
                    actor, blocks = RegionNativeModel().fixture(protocol)
                    bot = Client("Banks", protocol=protocol)
                    bot._live.movement, bot._live.blocks = actor, blocks
                    air, first, last = (_hashes_for_name("minecraft:" + name, protocol=protocol)[0]
                                        for name in ("air", upper, lower))
                    put_block(blocks, (0, 65, 0, 0), first)
                    for x in range(1, 6):
                        put_block(blocks, (x, 65, 0, 0), air)
                    # The reserved runout stays stone even when landing on ice.
                    put_block(blocks, (1, 64, 0, 0), last)
                    plans, inputs = [], []

                    async def send(packet, before_send=None):
                        if before_send:
                            before_send()
                        inputs.append(packet.client_tick)

                    actor._send_typed_input = send
                    rules = replace(RULES, vertical_radius=2, search_radius=4, preserve_ordinary_route=True)
                    goal = FootGoal((1, 65, 0))
                    result = await bot.navigate(goal, rules=rules, ticks=120, timeout=10,
                                                on_plan=lambda plan: plans.append(plan.nodes))
                    self.assertTrue(result.arrived, result)
                    self.assertEqual(plans, [((0, 66, 0), goal.position)])
                    self.assertEqual(result.stand_position, goal.position)
                    self.assertTrue(inputs)
                    self.assertEqual(result.input_frames_handed_off, len(inputs))
                    self.assertEqual(actor.state.velocity, (0., 0., 0.))

    async def test_frozen_landing_revokes_stone_braking_before_first_input(self):
        actor, blocks = RegionNativeModel().fixture(2259)
        bot = Client("Banks", protocol=2259)
        bot._live.movement, bot._live.blocks = actor, blocks
        air, ice = (_hashes_for_name("minecraft:" + name, protocol=2259)[0] for name in ("air", "ice"))
        put_block(blocks, (0, 65, 0, 0), ice)
        for x in range(1, 6):
            put_block(blocks, (x, 65, 0, 0), air)
        changed = False
        submitted = []

        async def send(packet, before_send=None):
            nonlocal changed
            if not changed and (packet.move.x or packet.move.y):
                changed = True
                put_block(blocks, (1, 64, 0, 0), ice)
            if before_send:
                before_send()
            submitted.append(packet.client_tick)

        actor._send_typed_input = send
        result = await bot.navigate(
            FootGoal((1, 65, 0)), ticks=120, timeout=8,
            rules=replace(RULES, vertical_radius=2, search_radius=4, preserve_ordinary_route=True),
            route_guard=lambda view: not (changed and view.phase == "adopted"),
        )
        self.assertTrue(changed)
        self.assertFalse(result.arrived)
        self.assertEqual(submitted, [])
        self.assertEqual(result.input_frames_handed_off, 0)

    async def test_drop_and_brake_on_known_ice(self):
        for protocol, floor in ((2225, "ice"), (2225, "packed_ice"), (2259, "ice")):
            with self.subTest(protocol=protocol, floor=floor):
                actor, blocks = RegionNativeModel().fixture(protocol)
                bot = Client("Ice", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                ice, = _hashes_for_name("minecraft:" + floor, protocol=protocol)
                air, = _hashes_for_name("minecraft:air", protocol=protocol)
                for x in range(-3, 9):
                    put_block(blocks, (x, 65, 0, 0), ice if x < 3 else air)
                    if x >= 3:
                        put_block(blocks, (x, 64, 0, 0), ice)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                rules = replace(RULES, vertical_radius=2, search_radius=4,
                                preserve_ordinary_route=True, prefer_feasible_ordinary=True)
                goal = FootGoal((4, 65, 0))
                with patch.object(actor, "_send_typed_input", side_effect=send):
                    result = await bot.navigate(goal, rules=rules, ticks=160, timeout=12)
                self.assertTrue(result.arrived, result)
                self.assertEqual(result.stand_position, goal.position)
                self.assertFalse(result.input_release_unconfirmed)

    async def test_partial_descent_from_a_settled_respawn_but_not_an_airborne_report(self):
        for ground in (None, False):
            with self.subTest(ground=ground):
                actor, blocks = RegionNativeModel().fixture()
                bot = Client("Ice", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                actor._reports.observed_ground = ground
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                ice, = _hashes_for_name("minecraft:ice", protocol=2259)
                for x in range(-2, 3):
                    for z in range(8):
                        put_block(blocks, (x, 65, z, 0), air if z else ice)
                        put_block(blocks, (x, 64, z, 0), ice)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                actor._send_typed_input = send
                rules = replace(RULES, search_radius=4, vertical_radius=3,
                                max_expansions=1200, prefer_feasible_ordinary=True)
                result = await bot.navigate(NearXZGoal((0, 7), 1), rules=rules, ticks=220, timeout=15)
                self.assertEqual(result.arrived, ground is None, result)
                self.assertFalse(result.input_release_unconfirmed)
                if ground is False:
                    self.assertEqual(result.frames, 0)

    async def test_brakes_on_first_ice_cell_without_changing_the_requested_route(self):
        for protocol in (2225, 2259):
            with self.subTest(protocol=protocol):
                actor, blocks = RegionNativeModel().fixture(protocol)
                bot = Client("Ice", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                ice, = _hashes_for_name("minecraft:ice", protocol=protocol)
                for x in (3, 4):
                    put_block(blocks, (x, 65, 0, 0), ice)
                inputs = []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    inputs.append((actor.input_position, packet.move.y))

                rules = replace(RULES, preserve_ordinary_route=True, prefer_feasible_ordinary=True)
                with patch.object(actor, "_send_typed_input", side_effect=send):
                    result = await bot.navigate(FootGoal((3, 66, 0)), rules=rules, ticks=100, timeout=6)
                self.assertTrue(result.arrived, result)
                self.assertTrue(any(position[0] >= 3 and forward < -.5 for position, forward in inputs))
                self.assertAlmostEqual(bot.movement_state.feet_position[0], 3.5, delta=.01)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                feet = bot.movement_state.feet_position
                self.assertFalse(blocks.terrain.dry_footprint(feet))
                self.assertEqual(bot.stationary_supported_feet(), feet)
                actor._motion.velocity = (.0005, 0., 0.)
                self.assertIsNone(bot.stationary_supported_feet())

    async def test_continuous_ice_travel_and_short_budget(self):
        for protocol, floor, ground, ticks in (
            (2225, "ice", None, 120),
            (2259, "packed_ice", True, 120),
            (2259, "ice", True, 9),
        ):
            with self.subTest(protocol=protocol, floor=floor, ticks=ticks):
                actor, blocks = RegionNativeModel().fixture(protocol)
                actor._reports.observed_ground = ground
                bot = Client("Ice", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                ice, = _hashes_for_name("minecraft:" + floor, protocol=protocol)
                for x in range(8):
                    put_block(blocks, (x, 65, 0, 0), ice)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                rules = replace(RULES, preserve_ordinary_route=True, prefer_feasible_ordinary=True)
                with patch.object(actor, "_send_typed_input", side_effect=send):
                    result = await bot.navigate(FootGoal((7, 66, 0)), rules=rules, ticks=ticks, timeout=10)
                self.assertTrue(result.movement_attempted)
                if ticks == 9:
                    self.assertEqual(result.status, "budget")
                    self.assertLessEqual(result.budget_ticks_charged, ticks)
                    self.assertGreater(result.release_frames_handed_off, 0)
                    continue
                self.assertTrue(result.arrived, result)
                self.assertLess(result.charged_ticks, 90)
                self.assertAlmostEqual(bot.movement_state.feet_position[0], 7.5, delta=.01)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertEqual(bot.movement_state.velocity, (0., 0., 0.))
                feet = bot.movement_state.feet_position
                self.assertFalse(blocks.terrain.dry_footprint(feet))
                self.assertEqual(bot.stationary_supported_feet(), feet)
                actor._motion.velocity = (.0005, 0., 0.)
                self.assertIsNone(bot.stationary_supported_feet())

    async def test_dry_stop_after_ice_can_continue_onto_snow_without_ground_report(self):
        for change in (None, "drift", "lost_floor"):
            with self.subTest(change=change):
                actor, blocks = RegionNativeModel().fixture()
                actor._reports.observed_ground = None
                bot = Client("Ice", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                ice, = _hashes_for_name("minecraft:ice", protocol=2259)
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                snow = _hashes_for_name("minecraft:snow_layer", protocol=2259)
                put_block(blocks, (0, 65, 0, 0), ice)
                put_block(blocks, (2, 66, 0, 0), snow[1])
                packets = []
                entered = []
                run = TreadCrossing.run

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet.move)

                async def at_step(crossing, source, *args, **kwargs):
                    self.assertEqual(source, (1, 66, 0))
                    self.assertTrue(crossing.owner.controls.release_input)
                    entered.append(len(packets))
                    if change == "drift":
                        actor._motion.velocity = (.0005, 0., 0.)
                    elif change == "lost_floor":
                        put_block(blocks, (1, 65, 0, 0), air)
                    return await run(crossing, source, *args, **kwargs)

                actor._send_typed_input = send
                with patch.object(TreadCrossing, "run", at_step):
                    result = await bot.navigate(FootGoal((2, 66, 0)), rules=RULES, ticks=50, timeout=4)
                self.assertTrue(entered)
                self.assertIsNone(bot.movement_state.on_ground)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertFalse(packets[-1].x or packets[-1].y)
                self.assertEqual(result.arrived, change is None, result)
                if change is None:
                    self.assertAlmostEqual(bot.movement_state.feet_position[1], 66.125)
                else:
                    self.assertFalse(any(v.x or v.y for v in packets[entered[0]:]))

    async def test_prepared_route_leaves_stopped_ice_for_snow_without_ground_report(self):
        protocol = 2225
        for floor in ("ice", "packed_ice"):
            with self.subTest(floor=floor):
                actor, blocks = RegionNativeModel().fixture(protocol)
                actor._reports.observed_ground = None
                bot = Client("Ice", protocol=protocol)
                bot._live.movement, bot._live.blocks = actor, blocks
                ice, = _hashes_for_name("minecraft:" + floor, protocol=protocol)
                snow = _hashes_for_name("minecraft:snow_layer", protocol=protocol)[1]
                for x in range(4):
                    put_block(blocks, (x, 65, 0, 0), ice)
                for x in range(4, 9):
                    put_block(blocks, (x, 66, 0, 0), snow)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()

                goal = FootGoal((7, 66, 0))
                rules = replace(RULES, preserve_ordinary_route=True, prefer_feasible_ordinary=True)
                attempt = bot.navigation_attempt(rules=rules, ticks=120, timeout=8)
                with patch.object(actor, "_send_typed_input", side_effect=send):
                    proposal = await attempt.prepare(AnyGoal((goal,)), timeout=4)
                    self.assertTrue(proposal.executable, proposal.plan)
                    self.assertEqual(proposal.plan.nodes, tuple((x, 66, 0) for x in range(8)))
                    result = await attempt.execute(proposal, goal=goal)

                self.assertTrue(result.arrived, result)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertIsNone(bot.movement_state.on_ground)
                x, y, z = bot.movement_state.feet_position
                self.assertAlmostEqual(x, 7.5, delta=.01)
                self.assertAlmostEqual(y, 66.125)
                self.assertAlmostEqual(z, .5)
