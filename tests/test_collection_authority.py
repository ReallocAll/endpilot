"""Collection handoffs with actual typed input and server-receipt peer."""
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot import FootGoal, NavigationRules, NavigationResult
from endpilot.blocks import HASHED_AIR_RUNTIME_ID
from endpilot.entities import Entities
import test_public_wire_receipts as core


class RouteViews(list):
    def __call__(self, view):
        self.append(view)
        return True


class Round4Peer(IsolatedAsyncioTestCase):
    # Reuse the real local typed message peer without inheriting its tests.
    bot, peer, connect, task, applied = (core.CoreContracts.bot,core.CoreContracts.peer,
        core.CoreContracts.connect,core.CoreContracts.task,core.CoreContracts.applied)

    play, stationary_collect_world = core.CoreContracts.play,core.CoreContracts.stationary_collect_world
    pickup_world = core.CoreContracts.pickup_world

    block, slot, drop, start_break = (core.CoreContracts.block,core.CoreContracts.slot,
        core.CoreContracts.drop,core.CoreContracts.start_break)

    async def test_take_before_release_with_cancelled_release_retains_uncertainty(self):
        bot, wire=await self.pickup_world()
        await self.applied(bot,wire,self.drop())
        drop,=bot.observed_drops
        directed=asyncio.Event()
        releases=[]
        async def blocked(packet):
            if not isinstance(packet,self.b.PlayerAuthInputPacket) or core.block_changes(packet):
                return
            if packet.move.x or packet.move.y:
                directed.set()
                # The first direction entered the real transport, but its
                # await is still outstanding when the own Take arrives.
                await asyncio.Future()
            elif directed.is_set():
                releases.append(packet)
                # This is cancellation of the neutral release transport,
                # not successful delivery or a passive Take.
                raise asyncio.CancelledError
        wire.on_send=blocked
        views=RouteViews()
        pending=self.task(bot.collect_drop(drop.runtime_id,ticks=5,timeout=2,route_guard=views))
        await asyncio.wait_for(directed.wait(),1)
        self.assertTrue(any(v.phase=="adopted" and v.plan_id is not None for v in views))
        self.assertTrue(any(v.phase=="executing" and v.nodes==v.plan.nodes[v.index:] for v in views))
        await self.applied(bot,wire,self.b.TakeItemActorPacket(item_id=drop.runtime_id,actor_id=core.PLAYER),
                           self.slot(core.DIRT,1))
        self.assertEqual(bot.inventory_count(core.DIRT),1)
        error=None
        try:
            await asyncio.wait_for(pending,2)
        except (RuntimeError,asyncio.CancelledError) as exc:
            error=exc
        self.assertTrue(releases,"the neutral transport actually entered and was cancelled")
        self.assertIsNotNone(error,"own Take cannot erase an unconfirmed active release")
        self.assertTrue(error.pickup_progress.input_release_unconfirmed)
        receipt=error.pickup_progress.take
        self.assertEqual((receipt.item_runtime_id,receipt.item_entity_id,receipt.collector_runtime_id),
                         (drop.runtime_id,drop.entity_id,core.PLAYER))


    async def test_passive_take_needs_no_extra_release(self):
        bot,wire=await self.play()
        await self.applied(bot,wire,self.drop())
        drop,=bot.observed_drops
        pending=self.task(bot.collect_drop(drop.runtime_id,ticks=0,timeout=2))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await self.applied(bot,wire,self.b.TakeItemActorPacket(item_id=drop.runtime_id,actor_id=core.PLAYER),
                           self.slot(core.DIRT,1))
        self.assertEqual((await asyncio.wait_for(pending,1)).item,drop)
        self.assertFalse(any(isinstance(q,self.b.PlayerAuthInputPacket) for q in wire.sent))
        self.assertEqual(bot.inventory_count(core.DIRT),1)


    async def test_invalid_park_wait_rejected_before_dispatch(self):
        bot, wire = await self.play()
        await self.applied(bot, wire, self.drop())
        drop, = bot.observed_drops
        for value in (0, -1, float("nan"), float("inf"), True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                await bot.collect_drop(drop, park_timeout=value)
        self.assertTrue(bot.interaction_idle)

    async def test_optional_park_wait_keeps_receipt_and_cancellation_contract(self):
        for mode in ("timed", "default", "take", "cancel"):
            with self.subTest(mode=mode):
                bot, wire = await self.play()
                await self.applied(bot, wire, self.drop())
                drop, = bot.observed_drops
                parked = asyncio.Event()

                async def approach(*_, on_parked, **kwargs):
                    if on_parked is not None:
                        on_parked()
                    parked.set()

                with patch.object(type(bot._live.movement), "_approach_drop", new=approach):
                    options = {} if mode == "default" else {"park_timeout": .02 if mode == "timed" else .5}
                    pending = self.task(bot.collect_drop(drop.runtime_id, timeout=1., **options))
                    await asyncio.wait_for(parked.wait(), .5)
                    if mode == "timed":
                        with self.assertRaises(TimeoutError) as failure:
                            await asyncio.wait_for(asyncio.shield(pending), .5)
                    elif mode == "cancel":
                        pending.cancel()
                        with self.assertRaises(asyncio.CancelledError) as failure:
                            await pending
                    else:
                        # A completed approach has not consumed the original
                        # own-Take waiter. Old default waits beyond a short grace.
                        if mode == "default":
                            await asyncio.sleep(.04)
                        self.assertFalse(pending.done())
                        await self.applied(bot, wire, self.b.TakeItemActorPacket(
                            item_id=drop.runtime_id, actor_id=core.PLAYER))
                        self.assertEqual((await asyncio.wait_for(pending, .5)).item, drop)
                        continue
                progress = failure.exception.pickup_progress
                self.assertEqual(progress.target, drop)
                self.assertIsNone(progress.take)
                self.assertIs(progress.input_release_unconfirmed, False)
                self.assertEqual(progress.charged_ticks, 0)

    async def test_mixed_collection_takes_only_the_original_actor(self):
        for kind in ("own", "other", "replacement"):
            with self.subTest(kind=kind):
                bot, wire = await self.play()
                await self.applied(bot, wire, self.drop())
                drop, = bot.observed_drops
                started = asyncio.Event()

                dry = NavigationRules(max_digs=0, max_placements=0, search_radius=5,
                                      allow_swimming=False, allow_sprinting=False, allow_parkour=False)
                rules = dry if kind == "own" else None
                observed = []

                async def passive(*args, **options):
                    observed.append(options["rules"])
                    started.set()

                with patch.object(bot._live.movement, "_approach_drop", passive):
                    pending = self.task(bot.collect_mixed_targets((drop,), ticks=0, timeout=1, rules=rules))
                    await asyncio.wait_for(started.wait(), 1)
                    self.assertEqual(observed, [rules or NavigationRules(max_digs=0, max_placements=0)])
                    incoming = []
                    if kind == "replacement":
                        substitute = self.drop()
                        substitute.id += 1
                        incoming.append(substitute)
                    collector = core.PLAYER + 1 if kind == "other" else core.PLAYER
                    incoming.append(self.b.TakeItemActorPacket(item_id=drop.runtime_id, actor_id=collector))
                    await self.applied(bot, wire, *incoming)
                    outcome, = (await pending).results
                wanted = {"own": "picked_up", "other": "picked_up_by_other", "replacement": "target_changed"}
                self.assertEqual(outcome.status, wanted[kind])
                if kind == "replacement":
                    self.assertIsNone(outcome.pickup)
                else:
                    self.assertEqual(outcome.pickup.item_entity_id, drop.entity_id)
                    self.assertEqual(outcome.pickup.collector_runtime_id, collector)
                await bot.close()

    async def make_current(self):
        with patch("endpilot.login.matches_vanilla_palette",return_value=True):
            bot,wire=await self.stationary_collect_world(protocol=2259)
        b=self.b
        await self.applied(bot,wire,
            *(self.block((x,y,z),2150698529 if y==99 else HASHED_AIR_RUNTIME_ID)
              for x in range(-5,3) for y in range(99,104) for z in range(0,7)),
            *(self.block((x,y,z),HASHED_AIR_RUNTIME_ID,layer=1)
              for x in range(-5,3) for y in range(99,104) for z in range(0,7)),
            self.block((-2,100,4),825916963))
        abilities=sum(1<<int(f) for f in (b.AbilitiesIndex.FLYING,b.AbilitiesIndex.NO_CLIP,b.AbilitiesIndex.WALK_SPEED))
        await self.applied(bot,wire,b.UpdateAbilitiesPacket(data=b.SerializedAbilitiesData(
            target_player=core.PLAYER,layers=[b.SerializedAbilitiesData.SerializedLayer(
                abilities_set=abilities,ability_values=0,walk_speed=.1)])))
        return bot,wire,(-2,100,4)



    async def test_multiple_drops_share_one_origin_step_and_the_remaining_ticks(self):
        for mode in ("step", "release", "no_support", "changed", "picked_up"):
            with self.subTest(mode=mode):
                bot, wire, _ = await self.make_current()
                b = self.b
                target = (-2, 100, 3)
                await self.applied(bot, wire, self.block(target, 825916963))
                calls, follows = [], []
                started = asyncio.Event()

                async def step(blocks, goal, rules, budget, *, route_guard):
                    from types import SimpleNamespace
                    from endpilot._navigation_attempt import NavigationRouteView
                    calls.append((goal, budget.remaining))
                    self.assertTrue(route_guard(NavigationRouteView()))
                    start = (-3, 100, 3)
                    for middle, ok in (((), True), (((-2, 100, 4),), True), (((-2, 100, 5),), False),
                                       (((-2, 101, 4),), False), (((-3, 100, 4), (-2, 100, 4)), False)):
                        plan = SimpleNamespace(nodes=(start, *middle, goal.position))
                        self.assertEqual(route_guard(NavigationRouteView(phase="adopted", plan=plan)), ok)
                    if mode == "changed":
                        await self.applied(bot, wire, self.block(target, 825916963))
                        self.assertFalse(route_guard(NavigationRouteView()))
                    budget._charge_frame(True)
                    budget._charge_frame(False, business=False)
                    if mode == "picked_up":
                        await self.applied(bot, wire,
                            b.TakeItemActorPacket(item_id=191, actor_id=core.PLAYER), self.slot(21, 1),
                            b.TakeItemActorPacket(item_id=192, actor_id=core.PLAYER), self.slot(21, 2))
                        self.assertFalse(route_guard(NavigationRouteView()))
                    return NavigationResult("stopped", 1, input_release_unconfirmed=mode=="release", charged_ticks=2)

                async def follow(*args, **kwargs):
                    follows.append(kwargs["ticks"])
                    started.set()

                with patch.object(bot._live.movement, "_navigate_goal", side_effect=step), \
                     patch.object(bot._live.movement, "_approach_drop", side_effect=follow):
                    pending = self.task(bot.collect_block(target, prefer_current=True, ticks=13, timeout=3))
                    await self.start_break(wire, target)
                    drops = [self.drop(i, position=(-1.5, 100.375, 3.5)) for i in (191, 192)]
                    for drop in drops:
                        drop.item = b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
                    floor = [self.block((-2,99,3), HASHED_AIR_RUNTIME_ID)] if mode == "no_support" else []
                    await self.applied(bot, wire, *floor, self.block(target, HASHED_AIR_RUNTIME_ID), *drops)
                    if mode not in ("release", "picked_up"):
                        await asyncio.wait_for(started.wait(), 1)
                        await self.applied(bot, wire,
                            b.TakeItemActorPacket(item_id=191, actor_id=core.PLAYER), self.slot(21, 1),
                            b.TakeItemActorPacket(item_id=192, actor_id=core.PLAYER), self.slot(21, 2))
                    result = await asyncio.wait_for(pending, 1)
                self.assertEqual(calls, [] if mode == "no_support" else [(FootGoal(target), 13)])
                self.assertEqual(result.drop_origin_route is None, mode == "no_support")
                self.assertEqual(result.input_release_unconfirmed, mode == "release")
                self.assertEqual(result.pickup_confirmed, mode != "release")
                if mode in ("release", "picked_up"):
                    self.assertFalse(follows)
                else:
                    self.assertEqual(follows[0], 13 if mode == "no_support" else 11)

    async def test_relocated_drop_can_resume_after_a_released_route(self):
        from endpilot._navigation_attempt import NavigationBudget

        bot, wire, target = await self.make_current()
        b = self.b
        attempts = asyncio.Queue()
        rules = NavigationRules(max_digs=0, max_placements=0, max_expansions=32)

        async def follow(blocks, entities, current, resolve, **kw):
            kw["_pickup"].budget = NavigationBudget(allowance=kw["ticks"], deadline=kw["deadline"],
                                                     expanded=7, input_frames_handed_off=3)
            kw["on_route_result"](NavigationResult("unknown", 2, reason="edge_unavailable",
                                                   expanded=7, charged_ticks=3), None)
            attempts.put_nowait((kw["ticks"], kw["rules"].max_expansions, kw["deadline"]))

        async def move(x, grounded):
            await self.applied(bot, wire, b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                runtime_id=191, new_position_x=x, new_position_y=100.125,
                new_position_z=4.5, is_on_ground=grounded)))

        with patch.object(bot._live.movement, "_approach_drop", side_effect=follow):
            pending = self.task(bot.collect_block(target, prefer_current=True, ticks=13, timeout=3, rules=rules))
            await self.start_break(wire, target)
            drop = self.drop(position=(-1.5, 100.125, 4.5))
            drop.item = b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
            await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID), drop)
            ticks, expansions, end = await asyncio.wait_for(attempts.get(), 1)
            self.assertEqual((ticks, expansions), (13, 32))
            await move(-1.4, True)
            await move(-.75, False)
            self.assertTrue(attempts.empty())
            await move(-.75, True)
            self.assertEqual(await asyncio.wait_for(attempts.get(), .5), (10, 25, end))
            await move(-1.5, True)
            self.assertTrue(attempts.empty())
            self.assertFalse(pending.done())
            await self.applied(bot, wire, b.TakeItemActorPacket(item_id=191, actor_id=core.PLAYER), self.slot(21, 1))
            result = await asyncio.wait_for(pending, 1)
            self.assertEqual(result.status, "collected")
            self.assertEqual(len(result.pickup_routes), 2)

    async def test_launched_drop_uses_its_landing_or_earlier_take(self):
        for mode in ("landing", "passive", "silent", "refused"):
            with self.subTest(mode=mode):
                bot, wire, target = await self.make_current()
                b = self.b
                started = asyncio.Event()
                positions = []
                allowed = True

                async def follow(blocks, entities, current, resolve, **kwargs):
                    positions.append(current.position)
                    started.set()

                with patch.object(bot._live.movement, "_approach_drop", side_effect=follow):
                    pending = self.task(bot.collect_block(target, prefer_current=True, ticks=40, timeout=3,
                                                           route_guard=lambda view: allowed))
                    await self.start_break(wire, target)
                    drop = self.drop(position=(-1.5, 100.375, 4.5))
                    drop.velocity = b.Vec3(x=.08, y=.2, z=0.)
                    drop.item = b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
                    await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID), drop)
                    await self.applied(bot, wire, b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                        runtime_id=191, new_position_x=-1.25, new_position_y=100.625, is_on_ground=False)))
                    await asyncio.sleep(.05)
                    self.assertFalse(started.is_set())
                    if mode == "refused":
                        allowed = False
                        result = await asyncio.wait_for(pending, 1)
                        self.assertEqual(result.status, "stopped")
                        self.assertFalse(result.pickup_confirmed)
                        self.assertFalse(started.is_set())
                        continue
                    if mode == "silent":
                        await asyncio.wait_for(started.wait(), 1.2)
                    if mode == "landing":
                        await self.applied(bot, wire, b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(
                            runtime_id=191, new_position_x=-.75, new_position_y=100.125,
                            new_position_z=4.5, is_on_ground=True)))
                        await asyncio.wait_for(started.wait(), .5)
                    await self.applied(bot, wire, b.TakeItemActorPacket(item_id=191, actor_id=core.PLAYER),
                                       self.slot(21, 1))
                    result = await asyncio.wait_for(pending, 1)
                    self.assertEqual(result.status, "collected")
                    expected = {"passive": [], "landing": [(-.75, 100.125, 4.5)],
                                "silent": [(-1.25, 100.625, 4.5)]}
                    self.assertEqual(positions, expected[mode])

    async def test_mined_drop_timeout_uses_current_owner_release_evidence(self):
        from endpilot._route_action import NavigationRun
        from endpilot._navigation_attempt import NavigationBudget
        from endpilot._route_state import InputState, CONTROL_RELEASE
        from endpilot._movement_wire import InputReceipt

        for kind, expected in (("no_handoff", False), ("released", False),
                               ("unconfirmed", None), ("native_debt", True)):
            with self.subTest(kind=kind):
                bot, wire, target = await self.make_current()
                movement = bot._live.movement
                following = asyncio.Event()

                async def follow(*args, **kwargs):
                    attempt = kwargs["_pickup"]
                    self.assertEqual(attempt.phase, "idle")
                    run = object.__new__(NavigationRun)
                    run.actor, run.motion = movement, movement._motion
                    run.controls = InputState()
                    attempt.budget = run.budget = NavigationBudget(allowance=20, deadline=None)
                    run._check_frame_allowance = lambda: None
                    run.dimension_is_current = lambda: True
                    if kind in ("released", "unconfirmed"):
                        submission = run._account_frame(
                            None, True, business=True, ground_release=CONTROL_RELEASE)
                        receipt = InputReceipt()
                        receipt.mark(1, (0, None), False, submission)
                        receipt.complete(submission)
                        self.assertNotEqual(attempt.phase, "idle")
                    self.assertEqual(run.budget.input_frames_handed_off,
                                     int(kind in ("released", "unconfirmed")))
                    following.set()
                    try:
                        await asyncio.Future()
                    finally:
                        if kind == "released":
                            self.assertTrue(run.settled_controls())
                        elif kind == "native_debt":
                            movement._motion.require_ground_release(389, unpredicted=True)

                with patch.object(movement, "_approach_drop", side_effect=follow):
                    pending = self.task(bot.collect_block(
                        target, prefer_current=True, ticks=40, timeout=1.5))
                    await self.start_break(wire, target)
                    drop = self.drop(position=(-1.5, 100.125, 4.5))
                    drop.item = self.b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
                    await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID), drop)
                    await asyncio.wait_for(following.wait(), 1)
                    result = await asyncio.wait_for(pending, 3)
                self.assertIs(result.mining_start_submitted, True)
                self.assertTrue(result.block_after.is_air)
                self.assertIs(result.input_release_unconfirmed, expected)
                self.assertFalse(result.pickup_confirmed)
                self.assertEqual(bot.inventory_count(21), 0)

    async def test_prefer_current_pickup_receives_full_unspent_ticks(self):
        bot, wire, target = await self.make_current()
        movement = bot._live.movement
        following = asyncio.Event()
        observed_ticks = []

        async def follow(*args, **kwargs):
            observed_ticks.append(kwargs["ticks"])
            following.set()
            await asyncio.Future()

        with patch.object(movement, "_approach_drop", side_effect=follow):
            pending = self.task(bot.collect_block(target, prefer_current=True, ticks=240, timeout=1.5))
            await self.start_break(wire, target)
            drop = self.drop(position=(-1.5, 100.125, 4.5))
            drop.item = self.b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
            await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID), drop)
            await asyncio.wait_for(following.wait(), 1)
            result = await asyncio.wait_for(pending, 3)

        self.assertIs(result.mining_start_submitted, True)
        self.assertTrue(result.block_after.is_air)
        self.assertFalse(result.pickup_confirmed)
        self.assertEqual(bot.inventory_count(21), 0)
        self.assertEqual(observed_ticks, [240])

    async def test_routed_pickup_uses_only_known_remaining_ticks(self):
        from dataclasses import replace

        for charged in (7, None):
            with self.subTest(charged=charged):
                bot, wire, target = await self.make_current()
                movement = bot._live.movement
                navigate = movement._navigate_goal
                observed_ticks, routes = [], []
                following = asyncio.Event()

                async def route(*args, **kwargs):
                    self.assertEqual(args[2], NavigationRules(max_digs=0, max_placements=0))
                    actual = await navigate(*args, **kwargs)
                    self.assertTrue(actual.arrived, actual)
                    routes.append(actual)
                    return replace(actual, charged_ticks=charged)

                async def follow(*args, **kwargs):
                    observed_ticks.append(kwargs["ticks"])
                    following.set()
                    await asyncio.Future()

                with patch.object(movement, "_navigate_goal", side_effect=route), patch.object(
                    movement, "_approach_drop", side_effect=follow
                ):
                    pending = self.task(bot.collect_block(target, prefer_current=False, ticks=240, timeout=1.5))
                    await self.start_break(wire, target)
                    drop = self.drop(position=(-1.5, 100.125, 4.5))
                    drop.item = self.b.SerializedNetworkItemStackDescriptor(id=21, stack_size=1)
                    await self.applied(bot, wire, self.block(target, HASHED_AIR_RUNTIME_ID), drop)
                    if charged is not None:
                        await asyncio.wait_for(following.wait(), 1)
                    result = await asyncio.wait_for(pending, 3)
                self.assertEqual(len(routes), 1)
                self.assertEqual(observed_ticks, [233] if charged is not None else [])
                self.assertTrue(result.block_after.is_air)
                self.assertFalse(result.pickup_confirmed)
                self.assertEqual(bot.inventory_count(21), 0)

    async def test_old_pickup_release_cannot_confirm_current_collection_owner(self):
        from endpilot.collection_receipts import BlockCollection, _CollectionObservation
        bot, _, target = await self.make_current()
        blocks = bot._live.blocks
        ob = _CollectionObservation(
            blocks, bot._live.entities, BlockCollection(target, "interrupted", blocks.observed_block(target)), blocks.life_epoch)
        self.assertIs(ob.result().input_release_unconfirmed, False)
        from endpilot._drop_attempt import _DropAttempt
        from endpilot._navigation_attempt import NavigationBudget
        from endpilot._movement_wire import InputReceipt

        def moving_attempt():
            attempt = _DropAttempt()
            attempt.budget = NavigationBudget.start(1, 1)
            submission = attempt.budget.submission(True)
            receipt = InputReceipt()
            receipt.mark(1, (0, None), False, submission)
            receipt.complete(submission)
            return attempt

        stale = ob.follow = moving_attempt()
        ob.follow = moving_attempt()
        stale.budget.settle_input(released=True)
        self.assertIsNone(ob.result(timed_out=True).input_release_unconfirmed)

    async def test_prefer_current_diagonal_real_start_and_active_pickup(self):
        bot,wire,target=await self.make_current()
        # Existing real encoded ray, distance and full dry stance proof.
        self.assertIsNotNone(bot.mining_face(target).face)
        writes=len(wire.sent)
        active=asyncio.Event()
        b=self.b
        async def follow(q):
            if isinstance(q,b.PlayerAuthInputPacket) and (q.move.x or q.move.y) and not core.block_changes(q):
                active.set()
        wire.on_send=follow
        views=RouteViews()
        pending=self.task(bot.collect_block(target,prefer_current=True,ticks=40,timeout=2,route_guard=views))
        await self.start_break(wire,target)
        # No direction before mining START: pickup itself legitimately uses
        # the shared navigation entry after the actual break.
        self.assertFalse(active.is_set())
        drop=self.drop(position=(-1.5,100.125,4.5))
        drop.item=b.SerializedNetworkItemStackDescriptor(id=21,stack_size=1)
        await self.applied(bot,wire,self.block(target,HASHED_AIR_RUNTIME_ID),drop)
        await asyncio.wait_for(active.wait(),1)
        self.assertTrue(any(v.phase=="adopted" and v.plan_id is not None for v in views))
        self.assertTrue(any(v.phase=="executing" and v.nodes==v.plan.nodes[v.index:] for v in views))
        await self.applied(bot,wire,b.TakeItemActorPacket(item_id=drop.runtime_id,actor_id=core.PLAYER),
                           self.slot(21,1))
        result=await asyncio.wait_for(pending,2)
        self.assertEqual(result.approach.source,"current_stance")
        self.assertEqual(result.approach.frames,0)
        self.assertIsNone(result.approach.navigation_result)
        self.assertIs(result.mining_start_submitted,True)
        self.assertTrue(result.pickup_confirmed)
        self.assertEqual(result.inventory_delta,1)
        self.assertTrue(any(core.block_changes(q)==(("START_DESTROY_BLOCK",target),) for q in wire.sent[writes:]))


    async def test_original_deadline_includes_wait_for_collection_owner(self):
        bot,wire,target=await self.make_current()
        lock=bot._live.block_collector._lock
        async with lock:
            start=asyncio.get_running_loop().time()
            result=await bot.collect_block(target,prefer_current=True,ticks=120,timeout=.04)
            self.assertLess(asyncio.get_running_loop().time()-start,.35)
        self.assertEqual(result.status,"budget_exhausted")
        self.assertIs(result.mining_start_submitted,False)
        self.assertFalse(any(core.block_changes(q) for q in wire.sent))


    async def test_current_selected_then_real_correction_rejects_without_replanning(self):
        bot,wire,target=await self.make_current()
        b=self.b;equipped,finish=asyncio.Event(),asyncio.Event()
        async def paused(q):
            if isinstance(q,b.MobEquipmentPacket):
                equipped.set()
                await finish.wait()
        wire.on_send=paused
        with patch.object(bot._live.movement,"_navigate_goal",side_effect=AssertionError("repeat approach")):
            pending=self.task(bot.collect_block(target,prefer_current=True,ticks=60,timeout=2))
            try:
                await asyncio.wait_for(equipped.wait(),1)
                await self.applied(bot,wire,b.MovePlayerPacket(player_id=core.PLAYER,
                    pos=b.Vec3(x=-3.5,y=101.62,z=3.5),rot=b.Vec2(),on_ground=True,reset_position=0))
            finally:
                finish.set()
            result=await asyncio.wait_for(pending,1)
        self.assertEqual(result.approach.source,"current_stance")
        self.assertIs(result.mining_start_submitted,False)
        self.assertFalse(any(core.block_changes(q) for q in wire.sent))


    async def test_live_guard_rejected_after_real_start_releases_mining_owner(self):
        bot,wire,target=await self.make_current()
        allowed=True
        pending=self.task(bot.collect_block(target,prefer_current=True,ticks=120,timeout=2,
            route_guard=lambda nodes:allowed))
        await self.start_break(wire,target)
        allowed=False
        result=await asyncio.wait_for(pending,1)
        self.assertEqual(result.status,"stopped")
        self.assertIs(result.mining_start_submitted,True)
        self.assertFalse(result.mining_release_unconfirmed)
        self.assertFalse(result.pickup_confirmed)
        self.assertNotEqual(result.block_after and result.block_after.is_air,True)
        self.assertTrue(any(("ABORT_DESTROY_BLOCK",target) in core.block_changes(q) and ("STOP_DESTROY_BLOCK",(0,0,0)) in core.block_changes(q) for q in wire.sent))


    async def test_guard_rejected_after_real_air_before_pickup_preserves_break_only(self):
        bot,wire,target=await self.make_current()
        allowed=True
        pending=self.task(bot.collect_block(target,prefer_current=True,ticks=120,timeout=2,
            route_guard=lambda nodes:allowed))
        await self.start_break(wire,target)
        await self.applied(bot,wire,self.block(target,HASHED_AIR_RUNTIME_ID))
        allowed=False
        result=await asyncio.wait_for(pending,1)
        self.assertEqual(result.status,"stopped")
        self.assertIs(result.mining_start_submitted,True)
        self.assertTrue(result.block_after.is_air)
        self.assertFalse(result.pickup_confirmed)
        self.assertFalse(result.mining_release_unconfirmed)
        self.assertEqual(bot.inventory_count(21),0)


