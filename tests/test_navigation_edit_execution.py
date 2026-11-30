import asyncio
from dataclasses import replace
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock

from endpilot import AllGoal, EntityNearGoal, FootGoal, ItemRegistrySnapshot, NavigationEdit, NavigationRules, PlayerAbilities, XZGoal
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
from endpilot.entities import Entities
from endpilot.movement import Movement
from test_placement import STONE, _PlacementHarness


START = (0, 100, 0)
DESTINATION = (4, 100, 0)
OBSTACLE = (2, 100, 0)
GAP = (1, 99, 0)
PICKAXE_ID = 100
STONE_ID = 101
STONE_NAME = "minecraft:stone"
DIG = NavigationRules(search_radius=5, vertical_radius=1, max_digs=1, dig_blocks=(STONE_NAME,))
PLACE = NavigationRules(search_radius=5, vertical_radius=1, max_placements=1)


class NavigationEditExecutionTests(_PlacementHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        movement = Movement(self.packets, 7)
        movement._unsubscribe = self.packets.subscribe_raw(movement._on_packet)
        self.bot._movement = self.blocks.movement = self.containers.movement = movement
        self.bot._inventory = self.inventory
        self.bot._creative._game_mode_generation = object()
        self.bot._creative.close = lambda: None
        self.bot._session = SimpleNamespace(
            item_registry=ItemRegistrySnapshot({PICKAXE_ID: "minecraft:stone_pickaxe", STONE_ID: STONE_NAME}),
            close=AsyncMock(),
        )
        self.movement = movement
        self.addAsyncCleanup(self.bot.close)

    async def corridor(self, *, obstacle=None, gap=None, tool=True, support=0, unknown_secondary=None,
                       end=DESTINATION[0]):
        terrain = []
        for x, y, z in product(range(-1, end + 2), range(98, 104), range(-1, 2)):
            cell = (x, y, z)
            tunnel = z == 0 and 0 <= x <= end and y in (100, 101)
            runtime_id = STONE if cell == obstacle or (not tunnel and cell != gap) else HASHED_AIR_RUNTIME_ID
            terrain.append(self.block(cell, runtime_id))
            if cell != unknown_secondary:
                terrain.append(self.block(cell, layer=1))
        x, y, z = START
        pose = self.b.MovePlayerPacket(
            player_id=7, pos=self.b.Vec3(x=x + 0.5, y=y + 1.62, z=z + 0.5),
            on_ground=True, reset_position=0,
        )
        await self.deliver(*terrain, pose,
                           self.slot(int(tool), item_id=PICKAXE_ID, block_runtime_id=0),
                           self.slot(support, slot=1, item_id=STONE_ID, block_runtime_id=STONE))
        self.wire.sent.clear()

    @property
    def goal(self):
        return AllGoal((XZGoal((DESTINATION[0], DESTINATION[2])), FootGoal(DESTINATION)))

    def mining_actions(self):
        return [action for packet in self.wire.sent if isinstance(packet, self.b.PlayerAuthInputPacket)
                for action in (packet.player_block_actions or ())]

    def placement_clicks(self):
        return [packet for packet in self.wire.sent if isinstance(packet, self.b.InventoryTransactionPacket)]

    async def arm_mining(self, **kwargs):
        sent = asyncio.Event()

        def observe(packet_id):
            if self.mining_actions():
                sent.set()

        stop = self.packets.subscribe_sent(observe)
        pending = asyncio.create_task(self.bot.navigate(self.goal, rules=DIG, **kwargs))
        self.addAsyncCleanup(self.stop_task, pending)
        try:
            await asyncio.wait_for(sent.wait(), 3)
        finally:
            stop()
        return pending

    async def test_dig_waits_for_air_then_replans_original_goal(self):
        await self.corridor(obstacle=OBSTACLE)
        plan = self.bot.plan_navigation(self.goal, rules=DIG)
        self.assertEqual(plan.status, "found")
        edit, = plan.edits
        self.assertEqual(edit, NavigationEdit("dig", edit.stance, OBSTACLE, STONE_NAME))
        self.assertEqual(self.wire.sent, [])
        plans = []
        pending = await self.arm_mining(on_plan=plans.append)
        actions = self.mining_actions()
        self.assertEqual([a.player_action_type.name for a in actions], ["START_DESTROY_BLOCK"])
        self.assertEqual((actions[0].pos.x, actions[0].pos.y, actions[0].pos.z), OBSTACLE)
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), edit.stance)
        await self.deliver(self.block(OBSTACLE, STONE), self.block(OBSTACLE, layer=1))
        self.assertFalse(pending.done())
        await self.deliver(self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 3)
        self.assertEqual((result.status, result.stand_position), ("reached", DESTINATION))
        self.assertEqual([plan.goal for plan in plans], [self.goal, self.goal])
        self.assertEqual(plans[1].edits, ())
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))
        self.assertIsNone(self.blocks.mining_target)

    async def test_partial_route_replans_for_a_distant_dig_then_reaches_original_goal(self):
        obstacle = (7, 100, 0)
        goal = FootGoal((9, 100, 0))
        rules = replace(DIG, vertical_radius=0)
        await self.corridor(obstacle=obstacle, end=goal.position[0])
        initial = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((initial.status, initial.endpoint, initial.edits), ("partial", (5, 100, 0), ()))

        plans = []
        mining = asyncio.Event()

        def observe(_):
            if self.mining_actions():
                mining.set()

        unsubscribe = self.packets.subscribe_sent(observe)
        pending = asyncio.create_task(self.bot.navigate(goal, rules=rules, on_plan=plans.append))
        self.addAsyncCleanup(self.stop_task, pending)
        try:
            await asyncio.wait_for(mining.wait(), 8)
        finally:
            unsubscribe()

        self.assertFalse(pending.done())
        self.assertEqual(plans[0], initial)
        conditional = plans[1]
        self.assertEqual((conditional.status, conditional.start, conditional.endpoint),
                         ("found", initial.endpoint, goal.position))
        edit, = conditional.edits
        self.assertEqual((edit.kind, edit.position), ("dig", obstacle))
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), edit.stance)
        action, = self.mining_actions()
        self.assertEqual(action.player_action_type.name, "START_DESTROY_BLOCK")
        self.assertEqual((action.pos.x, action.pos.y, action.pos.z), obstacle)

        await self.deliver(self.block(obstacle))
        result = await asyncio.wait_for(pending, 4)
        self.assertEqual((result.status, result.stand_position), ("reached", goal.position))
        self.assertEqual([plan.goal for plan in plans], [goal, goal, goal])
        self.assertEqual((plans[2].start, plans[2].edits), (edit.stance, ()))
        self.assertEqual(result.expanded, sum(plan.expanded for plan in plans))

    async def test_edit_does_not_authorize_a_partial_route(self):
        goal = FootGoal((9, 100, 0))
        rules = replace(DIG, vertical_radius=0)
        await self.corridor(obstacle=OBSTACLE, end=goal.position[0])

        plan = self.bot.plan_navigation(goal, rules=rules)
        self.assertEqual((plan.status, plan.nodes, plan.edits), ("unreachable", (), ()))
        result = await self.bot.navigate(goal, rules=rules)
        self.assertEqual((result.status, result.frames, result.stand_position), ("unreachable", 0, None))
        self.assertEqual(self.wire.sent, [])

    async def test_place_needs_debit_even_when_world_receipt_arrives_first(self):
        await self.corridor(gap=GAP, support=1)
        plan = self.bot.plan_navigation(self.goal, rules=PLACE)
        self.assertEqual([(edit.kind, edit.position) for edit in plan.edits], [("place", GAP)])
        pending = await self.arm_click(self.bot.navigate(self.goal, rules=PLACE, timeout=0.6))
        await self.deliver(self.block(GAP, STONE))
        self.assertFalse(pending.done())
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), START)
        self.assertEqual((await asyncio.wait_for(pending, 1)).status, "unknown")
        self.assertEqual(len(self.placement_clicks()), 1)
        self.assertEqual(self.inventory._observed_stack(1).count, 1)

    async def test_place_accepts_both_receipts_during_successful_write(self):
        await self.corridor(gap=GAP, tool=False, support=1)
        click_entered = asyncio.Event()
        click_return = asyncio.Event()
        b = self.b
        original_send = self.packets.send

        async def send(packet, **kwargs):
            if not isinstance(packet, b.InventoryTransactionPacket):
                await original_send(packet, **kwargs)
                return

            async def receive_before_return():
                await self.deliver(self.slot(0, slot=1), self.block(GAP, STONE))
                click_entered.set()
                await click_return.wait()

            self.wire.before_send = receive_before_return
            try:
                await original_send(packet, **kwargs)
            finally:
                self.wire.before_send = None

        self.packets.send = send
        pending = asyncio.create_task(self.bot.navigate(self.goal, rules=PLACE))
        self.addAsyncCleanup(self.stop_task, pending)
        await asyncio.wait_for(click_entered.wait(), 3)
        self.assertFalse(pending.done())
        self.assertEqual(self.movement._foot_cell(self.movement.input_position), START)
        click_return.set()
        result = await asyncio.wait_for(pending, 3)
        self.assertEqual((result.status, result.stand_position), ("reached", DESTINATION))
        self.assertEqual(len(self.placement_clicks()), 1)
        self.assertEqual(self.inventory._observed_stack(1).count, 0)

    async def test_combined_route_replans_between_placement_and_dig(self):
        await self.corridor(obstacle=OBSTACLE, gap=GAP, support=1)
        rules = replace(DIG, max_placements=1)
        plans = []
        pending = await self.arm_click(self.bot.navigate(self.goal, rules=rules, on_plan=plans.append))
        mining = asyncio.Event()
        stationary = asyncio.get_running_loop().create_future()

        def observe(packet_id):
            if self.mining_actions():
                mining.set()
            elif packet_id == self.b.PlayerAuthInputPacket.ID and not stationary.done():
                stationary.set_result(self.wire.sent[-1])

        unsubscribe = self.packets.subscribe_sent(observe)
        try:
            frame = await asyncio.wait_for(stationary, 1)
            self.assertEqual((frame.move.x, frame.move.y), (0, 0))
            self.assertEqual(self.movement._foot_cell((frame.pos.x, frame.pos.y, frame.pos.z)), START)
            await self.deliver(self.block(GAP, STONE), self.slot(0, slot=1))
            await asyncio.wait_for(mining.wait(), 3)
        finally:
            unsubscribe()
        self.assertEqual(self.inventory.selected_slot, 0)
        await self.deliver(self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 3)
        self.assertEqual((result.status, result.stand_position), ("reached", DESTINATION))
        self.assertEqual([[edit.kind for edit in plan.edits] for plan in plans], [["place", "dig"], ["dig"], []])
        self.assertEqual([plan.rules for plan in plans], [rules] * 3)

    async def test_placement_wait_uses_remaining_frame_budget_without_retrying(self):
        await self.corridor(gap=GAP, support=1)
        result = await self.bot.navigate(self.goal, rules=PLACE, ticks=1)
        frames = [frame for frame in self.wire.sent if isinstance(frame, self.b.PlayerAuthInputPacket)]
        self.assertEqual((result.status, result.frames, len(self.placement_clicks()), len(frames)),
                         ("unknown", 0, 1, 1))
        self.assertEqual((frames[0].move.x, frames[0].move.y), (0, 0))

    async def test_stop_and_cancel_drain_mining_release(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                await self.corridor(obstacle=OBSTACLE)
                pending = await self.arm_mining()
                if cancel:
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(pending, 1)
                else:
                    await asyncio.wait_for(self.movement.stop_moving(), 1)
                    self.assertEqual((await pending).status, "stopped")
                self.assertEqual([a.player_action_type.name for a in self.mining_actions()],
                                 ["START_DESTROY_BLOCK", "ABORT_DESTROY_BLOCK", "STOP_DESTROY_BLOCK"])
                self.assertFalse(self.blocks._mining_lock.locked())
                self.assertFalse(self.movement._action_lock.locked())

    async def test_close_drains_inflight_placement(self):
        await self.corridor(gap=GAP, support=1)
        pending = await self.arm_click(self.bot.navigate(self.goal, rules=PLACE))
        await asyncio.wait_for(self.bot.close(), 1)
        self.assertEqual((await pending).status, "stopped")
        self.assertIsNone(self.movement._navigation_edit)
        self.assertFalse(self.movement._action_lock.locked())
        self.assertEqual(len(self.placement_clicks()), 1)

    async def test_confirmed_dig_leaves_no_budget_for_new_obstacle(self):
        await self.corridor(obstacle=OBSTACLE)
        pending = await self.arm_mining()
        await self.deliver(self.block((3, 100, 0), STONE), self.block(OBSTACLE))
        result = await asyncio.wait_for(pending, 3)
        self.assertIn(result.status, ("unreachable", "unknown"))
        starts = [action for action in self.mining_actions() if action.player_action_type.name == "START_DESTROY_BLOCK"]
        self.assertEqual(len(starts), 1)

    async def test_suffix_blocked_by_plan_callback_prevents_both_edits(self):
        for rules, terrain in ((DIG, {"obstacle": OBSTACLE}), (PLACE, {"gap": GAP, "support": 1})):
            with self.subTest(rules=rules):
                await self.corridor(**terrain)
                plans = []

                def block_suffix(plan):
                    plans.append(plan)
                    packet = self.block((3, 100, 0), STONE)
                    self.blocks._on_packet(self.bot.protocol.encode(packet))

                result = await self.bot.navigate(self.goal, rules=rules, on_plan=block_suffix)
                self.assertIn(result.status, ("unreachable", "unknown"))
                self.assertEqual(len(plans), 1)
                self.assertTrue(plans[0].edits)
                self.assertGreater(result.expanded, plans[0].expanded)
                self.assertEqual(self.mining_actions(), [])
                self.assertEqual(self.placement_clicks(), [])

    async def test_edit_revalidation_cannot_exceed_the_navigation_expansion_budget(self):
        await self.corridor(obstacle=OBSTACLE)
        initial = self.bot.plan_navigation(self.goal, rules=DIG)
        self.assertEqual(initial.status, "found")
        self.assertTrue(initial.edits)
        rules = replace(DIG, max_expansions=initial.expanded)
        events = []

        def invalidate_observations(_):
            packet = self.block((3, 100, 0), STONE)
            self.blocks._on_packet(self.bot.protocol.encode(packet))

        result = await self.bot.navigate(self.goal, rules=rules, on_plan=invalidate_observations, on_event=events.append)
        self.assertEqual((result.status, result.expanded), ("budget", rules.max_expansions))
        self.assertEqual([(event.plan.status, event.adopted) for event in events if event.kind == "plan"],
                         [("found", True), ("budget", False)])
        self.assertEqual(self.mining_actions(), [])

    async def test_entity_entering_edit_stance_makes_the_dig_unnecessary(self):
        await self.corridor(obstacle=OBSTACLE)
        entities = self.bot._entities = self.movement._entities = Entities(self.packets, own_runtime_id=7)
        b = self.b
        actor_id, runtime_id = 41, 42
        entities._on_packet(self.bot.protocol.encode(b.AddActorPacket(
            entity_id=actor_id, runtime_id=runtime_id, actor_type="minecraft:villager_v2",
            pos=b.Vec3(x=4.5, y=100, z=0.5),
        )))
        goal = EntityNearGoal(actor_id, 0.1)
        plans = []

        def move_target(plan):
            plans.append(plan)
            if plan.edits:
                stance = plan.edits[0].stance
                entities._on_packet(self.bot.protocol.encode(b.MoveActorDeltaPacket(
                    move_data=b.MoveActorDeltaData(runtime_id=runtime_id, new_position_x=stance[0] + 0.5),
                )))

        result = await self.bot.navigate(goal, rules=DIG, on_plan=move_target)
        self.assertEqual(result.status, "reached")
        self.assertEqual([len(plan.edits) for plan in plans], [1, 0])
        self.assertEqual(result.stand_position, plans[0].edits[0].stance)
        self.assertEqual(self.mining_actions(), [])

    async def test_refuses_unavailable_tool_and_does_not_take_over_independent_mining(self):
        await self.corridor(obstacle=OBSTACLE, tool=False)
        result = await self.bot.navigate(self.goal, rules=DIG)
        self.assertIn(result.status, ("unreachable", "unknown"))
        self.assertEqual(self.wire.sent, [])
        await self.corridor(obstacle=OBSTACLE)
        await self.bot.start_mining(OBSTACLE, face=4)
        result = await asyncio.wait_for(self.bot.navigate(self.goal, rules=DIG), 2)
        self.assertIn(result.status, ("unreachable", "unknown"))
        self.assertEqual([a.player_action_type.name for a in self.mining_actions()], ["START_DESTROY_BLOCK"])
        self.assertEqual(self.blocks.mining_target.position, OBSTACLE)

    async def test_observed_ability_refusal_prevents_edits(self):
        self.bot._player_state = SimpleNamespace(abilities=PlayerAbilities(
            abilities_set=(1 << int(self.b.AbilitiesIndex.BUILD)) | (1 << int(self.b.AbilitiesIndex.MINE)),
        ))
        try:
            for rules, terrain in ((DIG, {"obstacle": OBSTACLE}), (PLACE, {"gap": GAP, "support": 1})):
                with self.subTest(rules=rules):
                    await self.corridor(**terrain)
                    plan = self.bot.plan_navigation(self.goal, rules=rules)
                    self.assertIn(plan.status, ("unreachable", "unknown"))
                    self.assertEqual(plan.edits, ())
                    result = await self.bot.navigate(self.goal, rules=rules)
                    self.assertIn(result.status, ("unreachable", "unknown"))
                    self.assertEqual(self.wire.sent, [])
        finally:
            self.bot._player_state = None

    async def test_unknown_secondary_layer_keeps_dig_prospective_and_sends_nothing(self):
        await self.corridor(obstacle=OBSTACLE, unknown_secondary=OBSTACLE)
        plan = self.bot.plan_navigation(self.goal, rules=DIG)
        self.assertEqual((plan.status, plan.edits), ("unknown", ()))
        result = await self.bot.navigate(self.goal, rules=DIG)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(self.wire.sent, [])
