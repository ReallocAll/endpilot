"""Typed route inputs, actual adopted plan ids and reentrant guard boundaries."""
import asyncio
from dataclasses import replace
from itertools import groupby, product
import math
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace as NS

from bedrock_protocol import DataItemEntry, DataItemInt64Payload
from endpilot import Client, FootGoal, NavigationPlan, NavigationRegion
from endpilot._route_action import NavigationRun
from endpilot._route_motion import _DirectWindowHandoff
from endpilot._route_state import RouteCursor, RouteTarget
from endpilot.block_data import _hashes_for_name
import native_ground as region


def directional(packet):
    return max(abs(packet.move.x), abs(packet.move.y)) > .001


def observe_speed(bot, actor, tick, active, *, vanilla=True):
    b = bot.protocol.binding
    boost = b.AttributeModifier(
        id="d208fc00-42aa-4aad-9276-d5446530de43", name="Sprinting speed boost",
        amount=.30, operation=b.AttributeModifierOperation.OPERATION_MULTIPLY_TOTAL,
        operand=b.AttributeOperands.OPERAND_CURRENT)

    attribute = b.AttributeData(name="minecraft:movement", default_value=.10,
                                current_value=.13 if active else .10,
                                modifiers=[boost] if active and vanilla else [])
    actor._on_packet(bot.protocol.encode(b.UpdateAttributesPacket(
        runtime_id=actor.player_id, tick=tick, attribute_data=[attribute])))


class RouteGuardCursorContracts(IsolatedAsyncioTestCase):
    def fixture(self):
        actor, blocks = region.RegionNativeModel().fixture()
        bot=Client("GuardCursor", protocol=2259)
        bot._live.movement, bot._live.blocks=actor,blocks
        rules=replace(region.RULES,preserve_ordinary_route=True,max_expansions=128)
        return actor,blocks,bot,rules


    async def test_straight_grade_keeps_approach_velocity_and_respects_a_veto(self):
        for dy, ground, veto in ((1, True, None), (-1, True, None), (1, None, None), (-1, None, None),
                                 (1, None, "launch"), (-1, None, "launch"),
                                 (1, None, "landing"), (-1, None, "landing"), (1, None, "correction")):
            with self.subTest(dy=dy, ground=ground, veto=veto):
                actor, blocks, bot, rules = self.fixture()
                actor._reports.observed_ground = ground
                material = "minecraft:stone" if dy > 0 else "minecraft:air"
                block, = _hashes_for_name(material, protocol=2259)
                for x in range(3, 10):
                    for z in range(-5, 6):
                        region.put_block(blocks, (x, 66 if dy > 0 else 65, z, 0), block)
                packets, launches, landings, invalidations = [], [], [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet)

                def observe(event):
                    if event.kind == "invalidated":
                        invalidations.append((event.reason, len(packets)))
                    if event.kind == "transition_completed":
                        landings.append((len(packets), bot.movement_state.velocity[0], actor._reports.observed_ground))
                        if veto == "correction":
                            b = bot.protocol.binding
                            x, y, z = actor.input_position
                            actor._on_packet(bot.protocol.encode(b.MovePlayerPacket(
                                player_id=1, pos=b.Vec3(x=x, y=y, z=z),
                                rot=b.Vec2(x=0, y=0), on_ground=True, reset_position=0)))

                def guard(view):
                    if view.phase == "executing" and view.nodes and view.nodes[0] == (3, 66 + dy, 0):
                        launches.append((bot.feet_position, bot.movement_state.velocity))
                        return veto != "launch"
                    return not (veto == "landing" and landings and view.nodes and view.nodes[0] == (4, 66 + dy, 0))

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((6, 66 + dy, 0)), ticks=100, timeout=10,
                                            rules=replace(rules, vertical_radius=1, search_radius=7),
                                            route_guard=guard, on_event=observe)
                self.assertTrue(launches, result)
                position, velocity = launches[0]
                self.assertAlmostEqual(position[0], 2.5, delta=.12)
                self.assertGreater(velocity[0], .01)
                self.assertFalse(result.input_release_unconfirmed)
                if veto != "launch":
                    (frame, speed, report), = landings
                    self.assertGreater(speed, .01)
                    self.assertIs(report, ground)
                if veto == "correction":
                    self.assertIn(("position_changed", frame), invalidations)
                elif veto == "landing":
                    self.assertEqual(result.status, "stopped")
                    self.assertTrue(all(not directional(p) for p in packets[frame:]))
                    self.assertAlmostEqual(bot.feet_position[0], 3.5, delta=.12)
                    self.assertAlmostEqual(bot.movement_state.velocity[0], 0., delta=.003)
                elif veto == "launch":
                    self.assertEqual(result.status, "stopped")
                    self.assertTrue(all(p.pos.x < 3 and abs(p.pos.y - 67.62) < .001 for p in packets))
                else:
                    self.assertTrue(result.arrived, result)

    async def test_dry_crossing_distinguishes_first_clear_swim_flag_from_swimming(self):
        for dy, swimming in ((1, False), (-1, False), (1, True)):
            with self.subTest(dy=dy, swimming=swimming):
                actor, blocks, bot, rules = self.fixture()
                actor._reports.observed_ground = None
                actor._swimming = None
                b = bot.protocol.binding
                flags = int(swimming) << int(b.ActorFlags.SWIMMING)
                data = b.SynchedActorData.CopyableDataList(data=[
                    DataItemEntry(id=0, payload=DataItemInt64Payload(value=flags))
                ])
                block, = _hashes_for_name("minecraft:stone" if dy > 0 else "minecraft:air", protocol=2259)
                for x in range(3, 10):
                    for z in range(-5, 6):
                        region.put_block(blocks, (x, 66 if dy > 0 else 65, z, 0), block)

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    if actor._swimming is None and dy * packet.pos_delta.y > .1:
                        actor._on_packet(bot.protocol.encode(b.SetActorDataPacket(
                            id=actor.player_id, tick=packet.client_tick, packed_items=data)))

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((6, 66 + dy, 0)), ticks=100, timeout=10,
                                            rules=replace(rules, vertical_radius=1, search_radius=7))
                self.assertIs(actor._swimming, swimming)
                self.assertEqual(result.arrived, not swimming, result)
                if not swimming:
                    self.assertFalse(result.input_release_unconfirmed)

    async def test_consecutive_steps_keep_momentum_unless_the_guard_stops_at_landing(self):
        for dy, ground, veto in product((1, -1), (None, True), (False, True)):
            with self.subTest(dy=dy, ground=ground, veto=veto):
                actor, blocks, bot, rules = self.fixture()
                actor._reports.observed_ground = ground
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                for x in range(3, 10):
                    for z in range(-5, 6):
                        floor = 66 + (dy if x == 3 else 2 * dy)
                        for y in range(min(65, floor - 1), max(66, floor)):
                            region.put_block(blocks, (x, y, z, 0), stone if y < floor else air)
                            region.put_block(blocks, (x, y, z, 1), air)
                if dy < 0 and ground is None:
                    # Walkable after landing, too low to serve as a descent runout.
                    region.put_block(blocks, (5, 66, 0, 0), stone)
                packets, launches, landings = [], [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet)
                    if packet.pos_delta.y > .4:
                        launches.append(bot.movement_state.velocity[0])

                def observe(event):
                    if event.kind == "transition_completed":
                        landings.append((len(packets), bot.movement_state.velocity[0]))

                def guard(view):
                    return not (veto and landings and view.nodes and view.nodes[0] == (4, 66 + 2 * dy, 0))

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((6, 66 + 2 * dy, 0)), ticks=100, timeout=10,
                                            rules=replace(rules, vertical_radius=2, search_radius=7),
                                            route_guard=guard, on_event=observe)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertEqual(len(landings), 1 if veto else 2)
                if dy > 0:
                    self.assertEqual(len(launches), len(landings))
                    self.assertGreater(min(launches), .01)
                frame, speed = landings[0]
                self.assertGreater(speed, .01)
                if veto:
                    self.assertEqual(result.status, "stopped")
                    self.assertTrue(all(not directional(p) for p in packets[frame:]))
                    self.assertAlmostEqual(bot.feet_position[0], 3.5, delta=.12)
                    self.assertAlmostEqual(bot.movement_state.velocity[0], 0., delta=.003)
                else:
                    self.assertTrue(result.arrived, result)
                    self.assertTrue(directional(packets[frame]))
                    if dy > 0:
                        self.assertGreater(packets[frame].pos_delta.y, .4)

    async def test_dry_steps_use_the_simulated_stop_across_changes_of_grade(self):
        for terrain, ground in (("crest", True), ("crest", None), ("valley", True), ("summit", True)):
            with self.subTest(terrain=terrain, ground=ground):
                actor, blocks, bot, rules = self.fixture()
                actor._reports.observed_ground = ground
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                valley = terrain == "valley"
                for z in range(-7, 8):
                    if valley:
                        # The low ceiling prevents jumping over the depression.
                        region.put_block(blocks, (2, 68, z, 0), stone)
                        region.put_block(blocks, (3, 65, z, 0), air)
                    else:
                        region.put_block(blocks, (3, 66, z, 0), stone)
                packets, landings, launches = [], [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet)
                    if packet.pos_delta.y > .4:
                        launches.append(actor.state.velocity[0])

                def observe(event):
                    if event.kind == "transition_completed":
                        landings.append((len(packets), actor.state.velocity[0]))

                actor._send_typed_input = send
                target = (3, 67, 0) if terrain == "summit" else (6, 66, 0)
                result = await bot.navigate(FootGoal(target), ticks=100, timeout=10, on_event=observe,
                                            rules=replace(rules, vertical_radius=1, search_radius=7))
                self.assertTrue(result.arrived, result)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertEqual(len(launches), 1)
                self.assertGreater(launches[0], .01)
                if terrain == "summit":
                    self.assertEqual(actor.state.velocity, (0, 0, 0))
                else:
                    self.assertEqual(len(landings), 2)
                    frame, speed = landings[0]
                    self.assertGreater(speed, .01)
                    self.assertTrue(directional(packets[frame]))
                    if valley:
                        self.assertGreater(packets[frame].pos_delta.y, .4)

    async def test_gap_runup_and_drop_can_coast_after_a_late_vanilla_boost(self):
        for gap, ground, vanilla, reset in (
            (None, True, True, True), (None, None, True, False), (None, True, False, False),
            (1, True, True, True), (3, None, True, False), (3, True, False, False),
        ):
            with self.subTest(gap=gap, ground=ground, vanilla=vanilla, reset=reset):
                actor, blocks, bot, rules = self.fixture()
                actor._reports.observed_ground = ground
                air, = _hashes_for_name("minecraft:air", protocol=2259)
                if gap is None:
                    goal = FootGoal((6, 65, 0))
                    rules = replace(rules, vertical_radius=1, search_radius=7)
                    for x in range(3, 10):
                        for z in range(-5, 6):
                            region.put_block(blocks, (x, 65, z, 0), air)
                else:
                    # Dirt uses the simulated crossing even at a standing start.
                    goal, rules = FootGoal((4, 66, 0)), region.RULES
                    dirt, = _hashes_for_name("minecraft:dirt", protocol=2259)
                    region.put_block(blocks, (gap - 1, 65, 0, 0), dirt)
                    for z in range(-8, 9):
                        region.put_block(blocks, (gap, 65, z, 0), air)
                boosted = False
                coast, plans = [], []

                async def send(packet, before_send=None):
                    nonlocal boosted
                    if before_send:
                        before_send()
                    if boosted and len(plans) == 1:
                        coast.append(packet)
                        if reset and len(coast) == 2:
                            observe_speed(bot, actor, coast[0].client_tick, False)
                    elif not boosted and packet.pos.x > (gap or 3) - .5 and directional(packet):
                        self.assertEqual(packet.move.y, 0)
                        self.assertEqual(packet.pos_delta.y, 0)
                        boosted = True
                        observe_speed(bot, actor, packet.client_tick - 1, True, vanilla=vanilla)

                actor._send_typed_input = send
                result = await bot.navigate(goal, ticks=100, timeout=10, on_plan=plans.append, rules=rules)
                self.assertTrue(boosted)
                self.assertTrue(coast)
                self.assertFalse(any(directional(p) or any("JUMP" in f.name for f in p.input_data)
                                     for p in coast))
                self.assertEqual(result.input_release_unconfirmed, not vanilla)
                self.assertEqual(result.arrived, reset, result)
                if vanilla:
                    self.assertEqual(actor.state.velocity, (0, 0, 0))

    async def test_rise_can_steer_into_a_level_turn_before_stopping(self):
        for ground, veto in ((True, False), (None, False), (True, True)):
            with self.subTest(ground=ground, veto=veto):
                actor, blocks, bot, rules = self.fixture()
                actor._reports.observed_ground = ground
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                for x in range(3, 10):
                    for z in range(-5, 7):
                        region.put_block(blocks, (x, 66, z, 0), stone)
                # A side wall makes the turn start at the top of the rise.
                for x in range(-8, 3):
                    for z in range(1, 7):
                        for y in (66, 67, 68):
                            region.put_block(blocks, (x, y, z, 0), stone)
                packets, landings = [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet)

                def observe(event):
                    if event.kind == "transition_completed":
                        landings.append((len(packets), actor.state.velocity[0]))

                def guard(view):
                    return not (veto and landings and view.nodes and view.nodes[0] == (3, 67, 1))

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((3, 67, 4)), ticks=100, timeout=10,
                                            rules=replace(rules, vertical_radius=1, search_radius=7),
                                            on_event=observe, route_guard=guard)
                self.assertFalse(result.input_release_unconfirmed, result)
                (frame, speed), = landings
                self.assertGreater(speed, .01)
                self.assertEqual(result.arrived, not veto)
                if veto:
                    self.assertFalse(any(directional(p) for p in packets[frame:]))
                    self.assertEqual(actor.state.velocity, (0, 0, 0))
                else:
                    self.assertGreater(packets[frame].pos_delta.z, .05)
                    self.assertGreater(packets[frame].pos_delta.x, 0)

    async def test_airborne_boost_allows_only_the_predicted_neutral_landing(self):
        for ground, vanilla, corrected in (
            (True, True, False), (None, True, False), (True, False, False), (None, True, True)
        ):
            with self.subTest(ground=ground, vanilla=vanilla, corrected=corrected):
                actor, blocks, bot, rules = self.fixture()
                actor._reports.observed_ground = ground
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                for x in range(3, 10):
                    for z in range(-5, 6):
                        region.put_block(blocks, (x, 66, z, 0), stone)
                boosted = False
                coast = []

                async def send(packet, before_send=None):
                    nonlocal boosted
                    if before_send:
                        before_send()
                    if boosted:
                        if corrected and not coast:
                            # A correction after the first neutral frame
                            # invalidates the rest of the predicted coast.
                            b = bot.protocol.binding
                            report = b.CorrectPlayerMovePredictionPacket(
                                tick=packet.client_tick, on_ground=False,
                                pos=b.Vec3(x=packet.pos.x - .04, y=packet.pos.y, z=packet.pos.z),
                                pos_delta=b.Vec3(x=0., y=.165, z=0.))
                            asyncio.get_running_loop().call_soon(actor._on_packet, bot.protocol.encode(report))
                        coast.append(packet)
                    elif .32 < packet.pos_delta.y < .35:
                        boosted = True
                        observe_speed(bot, actor, packet.client_tick - 1, True, vanilla=vanilla)

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((6, 67, 0)), ticks=100, timeout=10,
                                            rules=replace(rules, vertical_radius=1, search_radius=7))
                self.assertTrue(boosted)
                self.assertFalse(result.arrived)
                self.assertEqual(result.input_release_unconfirmed, not vanilla or corrected)
                if vanilla:
                    self.assertTrue(coast)
                    if corrected:
                        self.assertEqual(result.reason, "input_release_unconfirmed")
                    else:
                        self.assertAlmostEqual(bot.feet_position[1], 67)
                    self.assertFalse(any(directional(p) or any("JUMP" in f.name for f in p.input_data)
                                         for p in coast))

    async def test_neutral_coast_speed_reply_allows_a_new_route_from_the_upper_floor(self):
        # An earlier boost cuts one powered frame and leaves the heel
        # over the lower block. The upper cell may itself be the goal.
        for ground, reset, early, target, veto in (
            (None, True, False, 6, False), (True, True, False, 6, False), (None, False, False, 6, False),
            (None, True, True, 6, False), (True, True, True, 3, False), (None, True, True, 6, True),
        ):
            with self.subTest(ground=ground, reset=reset, early=early, target=target, veto=veto):
                actor, blocks, bot, rules = self.fixture()
                actor._reports.observed_ground = ground
                stone, = _hashes_for_name("minecraft:stone", protocol=2259)
                for x in range(3, 10):
                    for z in range(-5, 6):
                        region.put_block(blocks, (x, 66, z, 0), stone)
                plans, coast, resumed = [], [], []
                boosted = False

                async def send(packet, before_send=None):
                    nonlocal boosted
                    if before_send:
                        before_send()
                    if boosted and len(plans) == 1:
                        coast.append(packet)
                        if reset and len(coast) == 2:
                            observe_speed(bot, actor, coast[0].client_tick, False)
                    elif boosted:
                        resumed.append(packet)
                    elif abs(packet.pos_delta.y - (.33 if early else .25)) < .01:
                        boosted = True
                        observe_speed(bot, actor, packet.client_tick - 1, True)

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((target, 67, 0)), ticks=100, timeout=10, on_plan=plans.append,
                                            route_guard=lambda view: not (veto and len(plans) > 1 and view.phase == "executing"),
                                            rules=replace(rules, vertical_radius=1, search_radius=7))
                self.assertGreater(len(coast), 2)
                self.assertFalse(any(directional(packet) for packet in coast))
                self.assertFalse(result.input_release_unconfirmed)
                self.assertEqual(result.arrived, reset and not veto, result)
                if veto:
                    self.assertEqual(result.status, "stopped")
                    self.assertFalse(any(map(directional, resumed)))
                if early:
                    self.assertLess(coast[-1].pos.x, 3.3)
                    if result.arrived:
                        self.assertAlmostEqual(bot.feet_position[0], target + .5, delta=.12)
                if reset:
                    self.assertEqual([plan.nodes[0] for plan in plans], [(0, 66, 0), (3, 67, 0)])
                    self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))
                    self.assertLessEqual(result.charged_ticks, 100)

    async def test_delayed_boost_belongs_only_to_the_continuous_sprint(self):
        actor, _, bot, rules = self.fixture()
        actor._navigation_hunger = lambda: 20
        actor._reports.observed_ground = None
        b = bot.protocol.binding
        flags = b.PlayerAuthInputPacket.InputData
        packets = []
        async def send(packet, before_send=None):
            if before_send:
                before_send()
            packets.append(packet)
            if len(packets) == 6:
                observe_speed(bot, actor, packets[1].client_tick, True)
            elif len(packets) > 1 and flags.STOP_SPRINTING in packets[-2].input_data:
                observe_speed(bot, actor, packets[-2].client_tick, False)

        actor._send_typed_input = send
        result = await bot.navigate(FootGoal((7, 66, 0)), ticks=100, timeout=10,
                                    rules=replace(rules, allow_sprinting=True))
        self.assertTrue(result.arrived, result)
        self.assertEqual(sum(flags.START_SPRINTING in p.input_data for p in packets), 1)
        self.assertEqual(sum(flags.STOP_SPRINTING in p.input_data for p in packets), 1)
        self.assertGreater(max(p.pos_delta.x for p in packets), .25)
        self.assertFalse(result.input_release_unconfirmed)

    async def test_region_sprint_reserves_braking_space_and_releases_on_veto(self):
        for ground, offset, veto in ((True, 1., False), (None, 1., True), (True, .15, False)):
            with self.subTest(ground=ground, offset=offset, veto=veto):
                actor, _, bot, rules = self.fixture()
                actor._navigation_hunger = lambda: 20
                actor._reports.observed_ground = ground
                # Both centerlines are legal. Only the closer sphere can touch
                # the foot centers permitted by the sprint braking strip.
                avoid = NavigationRegion((3.5, 66., .5 + offset), .05, forbidden=True)
                rules = replace(rules, preserve_ordinary_route=False, allow_sprinting=True,
                                step_regions=(avoid,))
                packets = []
                flags = bot.protocol.binding.PlayerAuthInputPacket.InputData

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet)

                def guard(view):
                    return not (veto and view.phase == "executing" and len(packets) >= 5)

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((7, 66, 0)), rules=rules,
                                            ticks=100, timeout=10, route_guard=guard)
                self.assertEqual(result.status, "stopped" if veto else "reached", result)
                self.assertFalse(result.input_release_unconfirmed)
                self.assertEqual(any(flags.START_SPRINTING in p.input_data for p in packets), offset == 1.)
                self.assertEqual(any(flags.STOP_SPRINTING in p.input_data for p in packets), offset == 1.)
                if veto:
                    self.assertTrue(all(not directional(p) for p in packets[5:]))
                    self.assertEqual(actor._reports.observed_ground, ground)

    async def test_preserved_turn_follows_both_edges_without_waiting_for_rest(self):
        for regions in ((), (NavigationRegion((-3., 66., -3.), .5, forbidden=True),)):
            with self.subTest(regions=regions):
                actor, _, bot, rules = self.fixture()
                packets, plans = [], []

                async def send(packet, before_send=None):
                    if before_send:
                        before_send()
                    packets.append(packet)

                actor._send_typed_input = send
                result = await bot.navigate(FootGoal((3, 66, 3)), rules=replace(rules, step_regions=regions),
                                            ticks=100, timeout=10, on_plan=plans.append)
                self.assertTrue(result.arrived, result)
                plan, = plans
                cells = ((math.floor(p.pos.x), 66, math.floor(p.pos.z)) for p in packets)
                self.assertEqual(tuple(cell for cell, _ in groupby(cells)), plan.nodes)
                # A narrow turn changes direction with some incoming
                # momentum while keeping the whole body on the route.
                turning = [p for p in packets if min(abs(p.pos_delta.x), abs(p.pos_delta.z)) > .01]
                self.assertEqual(bool(turning), not regions)
                for p in turning:
                    # Avoid a second forward press while carrying speed through the pivot.
                    self.assertGreater(abs(p.move.x), abs(p.move.y))
                    for dx in (-.3, .3):
                        for dz in (-.3, .3):
                            self.assertIn((math.floor(p.pos.x+dx), 66, math.floor(p.pos.z+dz)), plan.nodes)

    async def test_local_crossing_publishes_only_its_approved_exit(self):
        cells = ((4, 66, 0), (5, 66, 0), (6, 66, 0))
        for nodes in (cells, cells[:2]):
            with self.subTest(finish_at_exit=len(nodes) == 2):
                goal = FootGoal(nodes[-1])
                staged = NavigationPlan(goal, region.RULES, 0, nodes[0], "found", nodes,
                                        cost=len(nodes) - 1, expanded=9)
                target = RouteTarget(goal=goal, preferred_goal=None, instances={}, follow_wake=None, pickup=None)
                cursor = RouteCursor(target=target, emit_event=None)
                run = NS(world=NS(advance_window=Mock()), cursor=cursor,
                         travel=NS(cruise=Mock()), flat_watch=NS(update=Mock()),
                         before_first_input=AsyncMock())
                await NavigationRun.activate_crossing(run, _DirectWindowHandoff(*nodes[:2], staged),
                                                      local_crossing=True)
                run.before_first_input.assert_awaited_once()
                self.assertEqual(cursor.plan.nodes, cells[:2])
                self.assertEqual(tuple(cursor.route), (cells[1],))
                self.assertEqual(cursor.plan.goal, goal)
                self.assertEqual(cursor.plan.expanded, 9)
                self.assertEqual(cursor.plan.status, "partial" if len(nodes) > 2 else "found")

    async def trial(self, mode):
        actor,blocks,bot,rules=self.fixture()
        p=actor.packets.protocol; b=p.binding
        views, packets, events, cut=[],[],[],[]
        in_handoff=False
        activated=False

        def guard(view):
            nonlocal activated
            views.append(view)
            if in_handoff and view.phase=="executing" and view.frames>=6 and not activated and mode in ("pose","terrain","stop","far_same","far_change"):
                activated=True
                cut.append((len(packets),view))
                if mode=="terrain":
                    blocks._on_packet(p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=2,y=66,z=0),
                        runtime_id=_hashes_for_name("minecraft:stone",protocol=2259)[0])))
                elif mode in ("far_same","far_change"):
                    material="air" if mode=="far_same" else "stone"
                    blocks._on_packet(p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=10,y=66,z=8),
                        runtime_id=_hashes_for_name("minecraft:"+material,protocol=2259)[0])))
                elif mode=="pose":
                    x,y,z=actor.input_position
                    actor._on_packet(p.encode(b.ServerPlayerPostMovePositionPacket(pos=b.Vec3(x=x,y=y,z=z))))
                else:
                    actor._request_motion_stop(actor._active_done)
            if activated and mode in ("ahead","behind"):
                cell=(4,66,0) if mode=="ahead" else (1,66,0)
                return cell not in view.nodes
            return True

        attempt=bot.navigation_attempt(rules=rules,ticks=120,timeout=12,guard=guard)
        proposal=await attempt.prepare(FootGoal((6,66,0)))
        self.assertTrue(proposal.executable)
        async def send(packet,before_send=None):
            nonlocal activated,in_handoff
            if len(packets)==12 and not activated and mode in ("ahead","behind","replan"):
                activated=True
                if mode=="replan":
                    blocks._on_packet(p.encode(b.UpdateBlockPacket(pos=b.BlockPos(x=4,y=66,z=0),
                        runtime_id=_hashes_for_name("minecraft:stone",protocol=2259)[0])))
            in_handoff=True
            try:
                if before_send: before_send()
            finally:
                in_handoff=False
            q=p.decode(p.encode(packet))
            packets.append((q,views[-1]))
        with patch.object(actor,"_send_typed_input",side_effect=send):
            result=await attempt.execute(proposal,on_event=events.append)
        self.assertEqual(events[-1].kind,"finished")
        self.assertEqual(result.expanded,attempt.expanded)
        return actor,blocks,proposal,result,views,packets,events,cut


    async def test_direct_and_prepared_sdk_navigation_use_the_same_view_guard(self):
        for prepared in (False, True):
            with self.subTest(prepared=prepared):
                actor, _, bot, rules = self.fixture()
                goal=FootGoal((6,66,0))
                views, sent = [], []
                def guard(view):
                    views.append(view)
                    return not (view.phase=="executing" and len(sent)>=12 and (4,66,0) in view.nodes)

                async def send(packet,before_send=None):
                    if before_send: before_send()
                    sent.append(actor.packets.protocol.decode(actor.packets.protocol.encode(packet)))

                with patch.object(actor,"_send_typed_input",side_effect=send):
                    if prepared:
                        attempt=bot.navigation_attempt(rules=rules,ticks=120,timeout=12)
                        proposal=await attempt.prepare(goal)
                        result=await attempt.execute(proposal,route_guard=guard)
                    else:
                        result=await bot.navigate(goal,rules=rules,ticks=120,timeout=12,route_guard=guard)
                self.assertEqual(result.status,"stopped")
                self.assertFalse(result.input_release_unconfirmed)
                self.assertTrue(any(directional(q) for q in sent[:12]))
                self.assertTrue(all(not directional(q) for q in sent[12:]))
                self.assertTrue(any(v.phase=="adopted" and v.nodes==v.plan.nodes for v in views))
                self.assertTrue(any(v.phase=="executing" and v.index>0 and v.nodes==v.plan.nodes[v.index:] for v in views))

    async def test_consumed_cells_not_future_suffix_but_future_veto_at_handoff(self):
        for mode in ("behind","ahead"):
            with self.subTest(mode=mode):
                actor,blocks,proposal,result,views,packets,events,_=await self.trial(mode)
                adopted=[v for v in views if v.phase=="adopted"]
                self.assertEqual(len(adopted),1)
                self.assertEqual(adopted[0].nodes,proposal.plan.nodes)
                self.assertEqual(adopted[0].frames,0)
                self.assertEqual(adopted[0].expanded,proposal.plan.expanded)
                direction_views=[v for q,v in packets if directional(q)]
                self.assertTrue(direction_views)
                self.assertEqual(direction_views[0].index,1)
                self.assertEqual(direction_views[0].frames,0)
                for v in direction_views:
                    self.assertEqual(v.nodes,v.plan.nodes[v.index:])
                    self.assertEqual(v.plan_id,adopted[0].plan_id)
                    self.assertEqual(v.expanded,proposal.plan.expanded)
                self.assertEqual([v.index for v in direction_views],sorted(v.index for v in direction_views))
                self.assertEqual([v.frames for v in direction_views],sorted(v.frames for v in direction_views))
                self.assertNotIn((1,66,0),direction_views[-1].nodes)
                self.assertFalse(result.input_release_unconfirmed)
                if mode=="behind":
                    self.assertEqual((result.status,result.stand_position),("reached",(6,66,0)))
                    self.assertGreater(actor.input_position[0],6.3)
                else:
                    self.assertEqual(result.status,"stopped")
                    self.assertIsNone(result.stand_position)
                    self.assertTrue(direction_views)
                    self.assertTrue(all(not directional(q) for q,_ in packets[12:]))


    async def test_reentrant_typed_obstacle_cannot_submit_stale_direction(self):
        actor,blocks,proposal,result,views,packets,events,cut=await self.trial("terrain")
        self.assertEqual(len(cut),1)
        n,view=cut[0]
        self.assertEqual(n,view.frames)
        self.assertEqual(view.nodes[0],(2,66,0))
        self.assertIs(blocks.terrain.level_walk_clearance(view.feet,view.feet),True)
        stale=[q for q,v in packets[n:] if directional(q) and v.plan_id==view.plan_id]
        if stale:
            # Confirm the exact typed proposal no longer has geometric
            # clearance; the current support/body is not itself embedded.
            self.assertIs(blocks.terrain.level_walk_clearance(view.feet,view.feet),True)
            q=stale[0]
            actual_next=(q.pos.x,q.pos.y-1.62,q.pos.z)
            self.assertIs(blocks.terrain.level_walk_clearance(view.feet,actual_next),False)
        self.assertEqual(stale,[], "a reentrant guard must not send the old now obstructed direction")


    async def test_reentrant_unrelated_packet_does_not_abort_proven_step(self):
        for mode in ("far_same","far_change"):
            with self.subTest(mode=mode):
                actor,blocks,proposal,result,views,packets,events,cut=await self.trial(mode)
                self.assertEqual(len(cut),1)
                n,view=cut[0]
                self.assertEqual(n,view.frames)
                q,actual_view=packets[n]
                self.assertTrue(directional(q))
                self.assertEqual(actual_view.plan_id,view.plan_id)
                self.assertEqual((result.status,result.stand_position),("reached",(6,66,0)))
                self.assertEqual(result.expanded,proposal.plan.expanded)
                self.assertEqual(sum(e.kind=="invalidated" for e in events),0)
                self.assertFalse(result.input_release_unconfirmed)


