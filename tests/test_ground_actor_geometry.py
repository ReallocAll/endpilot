"""Protocol 2225 ground actor geometry through the public observation API."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from endpilot.block_raycast import BlockRaycastResult

from bedrock_protocol import DataItemEntry, DataItemFloatPayload, DataItemInt64Payload

import test_public_wire_receipts as core


class GroundActorGeometry(IsolatedAsyncioTestCase):
    bot = core.CoreContracts.bot
    peer = core.CoreContracts.peer
    connect = core.CoreContracts.connect
    applied = core.CoreContracts.applied

    def spawn(self, b, runtime_id, *, scale=1., kind="chicken", size=(.6, .8)):
        data = b.SynchedActorData.CopyableDataList(data=[
            DataItemEntry(id=key, payload=DataItemInt64Payload(value=0)) for key in (0, 92)
        ] + [
            DataItemEntry(id=key, payload=DataItemFloatPayload(value=value))
            for key, value in ((38, scale), (53, size[0]), (54, size[1]))
        ])
        return b.AddActorPacket(entity_id=-runtime_id, runtime_id=runtime_id,
                                actor_type=f"minecraft:{kind}", pos=b.Vec3(x=4., y=64., z=3.),
                                velocity=b.Vec3(), data=data)

    def move(self, b, runtime_id, **fields):
        return b.MoveActorDeltaPacket(move_data=b.MoveActorDeltaData(runtime_id=runtime_id, **fields))

    async def test_grounded_horizontal_delta_updates_verified_adult_box(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80))
        self.assertIsNone(bot.observed_entity_geometry(80).bounding_box)
        await self.applied(bot, wire, self.move(b, 80, is_on_ground=True))
        self.assertIsNotNone(bot.observed_entity_geometry(80).bounding_box)
        for x, z in ((4.125, 3.25), (4.25, 3.5)):
            await self.applied(bot, wire, self.move(b, 80, new_position_x=x,
                                                  new_position_z=z, is_on_ground=True))
            observed = bot.observed_entity_geometry(80)
            self.assertEqual(observed.feet_position, (x, 64., z))
            self.assertEqual(bot.observed_navigation_target(80).feet_position, observed.feet_position)
            low, high = observed.bounding_box
            self.assertAlmostEqual(low[0], x - .3)
            self.assertAlmostEqual(high[1], 64.8)

    async def test_unproved_motion_cannot_be_recovered_by_horizontal_delta(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        for runtime_id, fields in enumerate((
            dict(new_position_x=4.125, new_position_z=3.25, is_on_ground=False),
            dict(new_position_x=4.125, new_position_y=65., new_position_z=3.25, is_on_ground=True),
            dict(new_position_x=4.125, new_position_z=3.25, is_on_ground=True, force_move=True),
        ), 80):
            with self.subTest(fields=fields):
                await self.applied(bot, wire, self.spawn(b, runtime_id),
                                   self.move(b, runtime_id, is_on_ground=True))
                self.assertIsNotNone(bot.observed_entity_geometry(runtime_id).bounding_box)
                await self.applied(bot, wire, self.move(b, runtime_id, **fields))
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).feet_position)
                await self.applied(bot, wire, self.move(b, runtime_id, new_position_x=4.25,
                                                        new_position_z=3.5, is_on_ground=True))
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).bounding_box)

    async def test_real_slab_transition_and_complete_landing(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        points = (
            (True, (0.4977456331253052, 64.5, 3.745026111602783)),
            (False, (0.4997096359729767, 65.0, 3.843932628631592)),
            (False, (0.5002108812332153, 64.0, 5.620052337646484)),
            (False, (0.40048348903656006, 64.5, 5.127278804779053)),
        )
        for runtime_id, (prior_ground, (x, y, z)) in enumerate(points, 80):
            await self.applied(
                bot, wire, self.spawn(b, runtime_id), self.move(b, runtime_id, is_on_ground=True)
            )
            if not prior_ground:
                # Sparse observation of the fall still leaves a current complete
                # contact report. Do not infer any missing coordinate from the fall.
                await self.applied(
                    bot,
                    wire,
                    self.move(
                        b,
                        runtime_id,
                        is_on_ground=False,
                        new_position_x=x,
                        new_position_y=y + 1.0,
                        new_position_z=z - 0.2,
                    ),
                )
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).bounding_box)
            await self.applied(
                bot,
                wire,
                self.move(
                    b, runtime_id, is_on_ground=True, new_position_x=x, new_position_y=y, new_position_z=z
                ),
            )
            observed = bot.observed_entity_geometry(runtime_id)
            self.assertIsNotNone(observed.bounding_box)
            self.assertEqual(observed.feet_position, (x, y, z))
            self.assertEqual(bot.observed_navigation_target(runtime_id).feet_position, (x, y, z))

    async def test_apparent_contact_without_ordinary_airborne_history_is_unknown(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        for runtime_id, (mode, scale) in enumerate(
            (
                ("forced_air", 1.0),
                ("forced_ground", 1.0),
                ("force_completion", 1.0),
                ("force_move_local_entity", 1.0),
                ("absolute_air", 1.0),
                ("mount", 1.0),
                ("resize", 1.0),
                ("motion", 1.0),
                ("missing_axis", 1.0),
                ("rising", 1.0),
                ("adult_size_invalid", 0.5),
            ),
            80,
        ):
            with self.subTest(mode=mode):
                air = dict(is_on_ground=False, new_position_x=4.0, new_position_y=64.5, new_position_z=3.0)
                if mode == "forced_air":
                    air["force_move"] = True
                if mode == "rising":
                    air["new_position_y"] = 63.5
                prior = self.move(b, runtime_id, **air)
                if mode == "absolute_air":
                    prior = b.MoveActorAbsolutePacket(
                        move_data=b.MoveActorAbsoluteData(
                            header=0, runtime_id=runtime_id, pos=b.Vec3(x=4.0, y=64.5, z=3.0)
                        )
                    )
                await self.applied(bot, wire, self.spawn(b, runtime_id, scale=scale), prior)
                if mode == "mount":
                    for kind in (b.ActorLinkType.RIDING, b.ActorLinkType.NONE):
                        await self.applied(
                            bot, wire, b.SetActorLinkPacket(link=b.ActorLink(a=-70, b=-runtime_id, type=kind))
                        )
                if mode == "resize":
                    for value in (.5, 1.):
                        data = b.SynchedActorData.CopyableDataList(data=[
                            DataItemEntry(id=38, payload=DataItemFloatPayload(value=value))
                        ])
                        await self.applied(bot, wire, b.SetActorDataPacket(id=runtime_id, packed_items=data))
                if mode == "motion":
                    await self.applied(
                        bot, wire, b.SetActorMotionPacket(runtime_id=runtime_id, motion=b.Vec3(y=0.3))
                    )
                await self.applied(
                    bot,
                    wire,
                    self.move(
                        b,
                        runtime_id,
                        is_on_ground=True,
                        new_position_x=None if mode == "missing_axis" else 4.1,
                        new_position_y=64.0,
                        new_position_z=3.1,
                        force_move=mode == "forced_ground",
                        force_completion=mode == "force_completion",
                        force_move_local_entity=mode == "force_move_local_entity",
                    ),
                )
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).bounding_box)

    async def test_single_axis_keeps_only_same_grounded_anchor(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)

        def link(runtime, kind):
            return b.SetActorLinkPacket(link=b.ActorLink(a=-70, b=-runtime, type=kind))

        def absolute(runtime):
            return b.MoveActorAbsolutePacket(
                move_data=b.MoveActorAbsoluteData(
                    runtime_id=runtime, header=1, pos=b.Vec3(x=4.0, y=64.0, z=3.0)
                )
            )

        interruptions = (
            lambda runtime: (),
            lambda runtime: (self.move(b, runtime, force_move=True, new_position_x=5.0, is_on_ground=True),),
            lambda runtime: (absolute(runtime),),
            lambda runtime: (link(runtime, b.ActorLinkType.RIDING), link(runtime, b.ActorLinkType.NONE)),
            lambda runtime: (b.SetActorMotionPacket(runtime_id=runtime, motion=b.Vec3(x=0.2, y=0.3, z=0.1)),),
            lambda runtime: (b.RemoveActorPacket(entity_id=-runtime), self.spawn(b, runtime)),
            lambda runtime: (
                self.move(
                    b, runtime, new_position_x=4.0, new_position_y=64.0, new_position_z=3.0, is_on_ground=True
                ),
            ),
        )
        for runtime, interrupt in enumerate(interruptions, 80):
            with self.subTest(runtime=runtime):
                await self.applied(
                    bot,
                    wire,
                    self.spawn(b, runtime),
                    self.move(b, runtime, is_on_ground=True),
                    self.move(b, runtime, new_position_x=4.125, is_on_ground=True),
                    self.move(b, runtime, new_position_z=3.25, is_on_ground=True),
                )
                self.assertEqual(bot.observed_entity_geometry(runtime).feet_position, (4.125, 64.0, 3.25))
                await self.applied(
                    bot,
                    wire,
                    *interrupt(runtime),
                    self.move(b, runtime, new_position_z=3.5, is_on_ground=True),
                )
                result = bot.observed_entity_geometry(runtime)
                self.assertEqual(result.feet_position, (4.125, 64.0, 3.5) if runtime == 80 else None)

    async def test_horizontal_delta_needs_prior_ground_and_adult_scale(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80), self.spawn(b, 81, scale=.5),
                           self.move(b, 81, is_on_ground=True))
        for runtime_id in (80, 81):
            with self.subTest(runtime_id=runtime_id):
                await self.applied(bot, wire, self.move(b, runtime_id, new_position_x=4.125,
                                                       new_position_z=3.25, is_on_ground=True))
                self.assertIsNone(bot.observed_entity_geometry(runtime_id).bounding_box)

    async def test_navigation_uses_current_grounded_adult_feet_only(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        for runtime, (kind, size) in enumerate((
            ("pig", (.9, .9)), ("sheep", (.9, 1.3)), ("mooshroom", (.9, 1.3)), ("cow", (.9, 1.3))
        ), 80):
            with self.subTest(kind=kind):
                await self.applied(bot, wire, self.spawn(b, runtime, kind=kind, size=size))
                self.assertIsNone(bot.observed_navigation_target(runtime))
                await self.applied(bot, wire, self.move(b, runtime, new_position_x=5., is_on_ground=True))
                target = bot.observed_navigation_target(runtime)
                self.assertEqual(target.entity.entity_id, -runtime)
                self.assertEqual(target.feet_position, (5., 64., 3.))
                await self.applied(bot, wire, self.move(b, runtime, is_on_ground=False, new_position_y=64.5))
                self.assertIsNone(bot.observed_navigation_target(runtime))
        for runtime, size, scale in ((90, (.9, .9), .5), (91, (.9, 1.2), 1.)):
            await self.applied(bot, wire, self.spawn(b, runtime, kind="pig", size=size, scale=scale),
                               self.move(b, runtime, is_on_ground=True))
            self.assertIsNone(bot.observed_navigation_target(runtime))

    async def test_distant_uncertain_hostile_is_never_a_cursor_target(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80, kind="pig", size=(.9, .9)),
                           self.move(b, 80, is_on_ground=True))
        zombie = self.spawn(b, 81, kind="zombie", size=(.6, 1.9))
        zombie.attributes = [b.SyncedAttribute(name="minecraft:health", current_value=20., max_value=20.),
                             b.SyncedAttribute(name="minecraft:movement", current_value=.2, max_value=1.)]
        zombie.pos = b.Vec3(x=40., y=64., z=2.)
        await self.applied(bot, wire, zombie, self.move(b, zombie.runtime_id, is_on_ground=False))
        self.assertIsNone(bot.observed_entity_geometry(81).bounding_box)
        creeper = self.spawn(b, 83, kind="creeper", size=(.6, 1.7))
        creeper.attributes = zombie.attributes
        creeper.pos = b.Vec3(x=-30., y=64., z=1.)
        await self.applied(bot, wire, creeper)
        self.assertIsNone(bot.observed_entity_geometry(83).bounding_box)
        with patch.object(bot._live.movement, "_entity_input_cursor_pose",
                          return_value=((4., 64.5, 1.), (0., 0.))), patch.object(
                bot._live.blocks, "_raycast_public_view", return_value=BlockRaycastResult("miss", 0)):
            selected = bot.entity_at_cursor(source="input")
            self.assertEqual(selected.status, "hit")
            self.assertEqual(selected.entity.runtime_id, 80)
            with patch("endpilot.entity_view.monotonic", return_value=float("inf")):
                self.assertEqual(bot.entity_at_cursor(source="input").status, "unknown")
            creeper.runtime_id, creeper.entity_id = 82, -82
            creeper.pos = b.Vec3(x=4., y=64., z=2.)
            await self.applied(bot, wire, creeper)
            self.assertEqual(bot.entity_at_cursor(source="input").status, "unknown")

    async def test_partial_ground_actor_uncertainty_keeps_all_supported_planes(self):
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80), self.move(b, 80, is_on_ground=True))
        for runtime, point in ((81, (38., 64., 2.)), (82, (4., 65., 2.)), (83, (4., 64., 2.))):
            skeleton = self.spawn(b, runtime, kind="skeleton", size=(.6, 1.9))
            skeleton.pos = b.Vec3(x=point[0], y=point[1], z=point[2])
            skeleton.attributes = [b.SyncedAttribute(name="minecraft:health", current_value=20., max_value=20.),
                                   b.SyncedAttribute(name="minecraft:movement", current_value=.2, max_value=1.)]
            with (patch.object(bot._live.movement, "_entity_input_cursor_pose",
                               return_value=((4., 64.5, 1.), (0., 0.))),
                  patch.object(bot._live.blocks, "_raycast_public_view", return_value=BlockRaycastResult("miss", 0))):
                await self.applied(bot, wire, skeleton)
                self.assertIsNone(bot.observed_entity_geometry(runtime).bounding_box)
                selected = bot.entity_at_cursor(source="input")
                self.assertEqual(selected.status, "unknown" if runtime==83 else "hit")
                if runtime == 81:
                    actors=bot._live.entities.actors
                    instance=actors.actor_instance(runtime)
                    instance.envelope_moving=True
                    with patch("endpilot.entity_view.monotonic", return_value=instance.envelope_at+3.):
                        self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
                    instance.envelope_moving=False
                    velocity=instance.state.reported_velocity
                    instance.update(reported_velocity=(.6,0.,0.))
                    self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
                    instance.update(reported_velocity=velocity)
                    with patch.object(actors, "runtime", side_effect=lambda eid: None if eid==-runtime else 80):
                        self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
                    with patch.object(actors, "_local_uncertainty_box", return_value=((38., 60., 2.),(39., 61., 3.))):
                        self.assertEqual(bot.entity_at_cursor(source="input").status,"unknown")
                await self.applied(bot, wire, b.RemoveActorPacket(entity_id=-runtime))

    async def test_2259_typed_sheep_goal_uses_only_current_adult_grounded_geometry(self):
        from endpilot import EntityNearGoal, NavigationRules
        bot=self.bot(protocol=2259)
        wire=self.peer(bot)
        b=wire.protocol.binding
        with patch("endpilot.login.matches_vanilla_palette",return_value=True):
            await self.connect(bot,wire)
        for rid,kind,scale,size in ((80,"sheep",1.,(.9,1.3)),(81,"sheep",.5,(.9,1.3)),
                                    (82,"sheep",1.,(.9,1.2)),(83,"zombie",1.,(.6,1.9))):
            await self.applied(bot,wire,self.spawn(b,rid,kind=kind,scale=scale,size=size))
            self.assertIsNone(bot.observed_navigation_target(rid))
            await self.applied(bot,wire,self.move(b,rid,is_on_ground=True))
            target=bot.observed_navigation_target(rid)
            if rid != 80:
                self.assertIsNone(target)
                continue
            self.assertEqual(target.feet_position,(4.,64.,3.))
            self.assertEqual(target.feet_position,bot.observed_entity_geometry(rid).feet_position)
            await self.applied(bot,wire,self.move(b,rid,is_on_ground=True,new_position_x=4.2,new_position_z=3.4))
            self.assertEqual(bot.observed_navigation_target(rid).feet_position,
                             bot.observed_entity_geometry(rid).feet_position)
            rules=NavigationRules(search_radius=4,max_expansions=20)
            for goal in (EntityNearGoal(-rid,1.5),EntityNearGoal(-rid,1.5,expected_actor_type="minecraft:pig")):
                plan=await bot.plan_navigation_async(goal,rules=rules,timeout=1.)
                self.assertEqual((plan.status,plan.expanded),("unknown",0))
            await self.applied(bot,wire,self.move(b,rid,is_on_ground=False,new_position_y=64.25))
            self.assertIsNone(bot.observed_navigation_target(rid))
            goal=EntityNearGoal(-rid,1.5,expected_actor_type="minecraft:sheep")
            plan=await bot.plan_navigation_async(goal,rules=rules,timeout=1.)
            self.assertEqual((plan.status,plan.expanded),("unknown",0))
            await self.applied(bot,wire,b.RemoveActorPacket(entity_id=-rid))
            self.assertIsNone(bot.observed_navigation_target(rid))
        await self.applied(bot,wire,self.spawn(b,84,kind="sheep",size=(.9,1.3)),
                           self.move(b,84,is_on_ground=True))
        self.assertIsNotNone(bot.observed_navigation_target(84))
        for flags in (1 << int(b.ActorFlags.SWIMMING),0):
            metadata=b.SynchedActorData.CopyableDataList(data=[
                DataItemEntry(id=0,payload=DataItemInt64Payload(value=flags))])
            await self.applied(bot,wire,b.SetActorDataPacket(id=84,packed_items=metadata))
            self.assertIsNone(bot.observed_navigation_target(84))


    async def test_2259_adult_sheep_axis_omission_only_retains_an_existing_anchor(self):
        bot=self.bot(protocol=2259)
        wire=self.peer(bot)
        b=wire.protocol.binding
        with patch("endpilot.login.matches_vanilla_palette",return_value=True):
            await self.connect(bot,wire)
        await self.applied(bot,wire,self.spawn(b,80,kind="sheep",size=(.9,1.3)),
                           self.move(b,80,is_on_ground=True),
                           self.move(b,80,is_on_ground=True,new_position_z=3.25),
                           self.move(b,80,is_on_ground=True,new_position_x=4.125))
        target=bot.observed_navigation_target(80)
        self.assertEqual(target.feet_position,(4.125,64.,3.25))
        await self.applied(bot,wire,self.move(b,80,is_on_ground=False,new_position_y=64.4),
                           self.move(b,80,is_on_ground=True,new_position_z=3.5,new_position_y=64.),
                           self.move(b,80,is_on_ground=True,new_position_x=4.25))
        self.assertIsNone(bot.observed_navigation_target(80))
        for rid in (81,82):
            await self.applied(bot,wire,self.spawn(b,rid,kind="sheep",size=(.9,1.3)),
                               self.move(b,rid,is_on_ground=True))
            self.assertIsNotNone(bot.observed_navigation_target(rid))
            if rid==81:
                await self.applied(bot,wire,self.move(b,rid,is_on_ground=True,
                    force_move=True,new_position_z=3.75))
            else:
                for kind in (b.ActorLinkType.RIDING,b.ActorLinkType.NONE):
                    await self.applied(bot,wire,b.SetActorLinkPacket(link=b.ActorLink(a=-70,b=-rid,type=kind)))
                await self.applied(bot,wire,self.move(b,rid,is_on_ground=True,new_position_z=3.75))
            self.assertIsNone(bot.observed_navigation_target(rid))

    async def test_2259_sheep_contact_recovery_requires_explicit_xyz_after_air(self):
        bot=self.bot(protocol=2259)
        wire=self.peer(bot)
        b=wire.protocol.binding
        with patch("endpilot.login.matches_vanilla_palette",return_value=True):
            await self.connect(bot,wire)
        controls=(
            (True, False, True, True),
            (False, False, True, False),
            (True, True, True, False),
            (True, False, False, False),
        )
        for rid,(complete,forced,air,recovered) in enumerate(controls,80):
            with self.subTest(rid=rid):
                await self.applied(bot,wire,self.spawn(b,rid,kind="sheep",size=(.9,1.3)),
                                   self.move(b,rid,is_on_ground=True))
                self.assertIsNotNone(bot.observed_navigation_target(rid))
                if air:
                    # Direct pre-contact and contact coordinates observed from
                    # the same adult in the angled stock 2259 experiment.
                    await self.applied(bot,wire,self.move(b,rid,is_on_ground=False,
                        new_position_x=-.2331986427307129,new_position_y=64.31227111816406,
                        new_position_z=8.227191925048828))
                    self.assertIsNone(bot.observed_navigation_target(rid))
                await self.applied(bot,wire,self.move(b,rid,is_on_ground=True,force_move=forced,
                    new_position_x=-.2574073076248169 if complete else None,new_position_y=64.,
                    new_position_z=8.317461967468262))
                target=bot.observed_navigation_target(rid)
                self.assertEqual(target is not None,recovered)
                self.assertEqual(bot.observed_entity_geometry(rid).bounding_box is not None,recovered)

    async def test_bound_visibility_rechecks_contact_before_first_direction(self):
        import asyncio
        from endpilot import Client, EntityVisibilityGoal
        from endpilot.entities import Entities
        from native_ground import RegionNativeModel, RULES

        for outcome in ("land", "replace", "stop"):
            with self.subTest(outcome=outcome):
                actor, blocks = RegionNativeModel().fixture()
                bot = Client("Contact", protocol=2259)
                bot._live.movement, bot._live.blocks = actor, blocks
                actor._entities = Entities(actor.packets, own_runtime_id=1)
                protocol = actor.packets.protocol
                b = protocol.binding

                def apply(packet):
                    actor._entities._on_packet(protocol.encode(packet))
                    actor.route_signals.notify()

                spawn = self.spawn(b, 80, kind="sheep", size=(.9, 1.3))
                spawn.pos = b.Vec3(x=4.5, y=66., z=.5)
                apply(spawn)
                apply(self.move(b, 80, is_on_ground=True))
                goal = EntityVisibilityGoal(-80, aim_offset=(0., .4, 0.), max_distance=2.,
                                            expected_actor_type="minecraft:sheep")
                airborne = asyncio.Event()
                submitted = []

                async def send(packet, *, before_send):
                    if not airborne.is_set():
                        apply(self.move(b, 80, is_on_ground=False, new_position_y=66.3))
                        airborne.set()
                    before_send()
                    submitted.append(packet)

                with patch.object(actor, "_send_typed_input", side_effect=send):
                    task = asyncio.create_task(bot.navigate(goal, rules=RULES, timeout=3))
                    async with asyncio.timeout(2):
                        while not task.done() and not (airborne.is_set() and actor.route_signals.wake is not None):
                            await asyncio.sleep(.005)
                    if task.done():
                        self.fail(str(task.result()))
                    self.assertFalse(submitted)
                    if outcome == "stop":
                        await bot.stop_moving()
                    else:
                        if outcome == "replace":
                            apply(b.RemoveActorPacket(entity_id=-80))
                            apply(spawn)
                        apply(self.move(b, 80, is_on_ground=True, new_position_x=.6,
                                        new_position_y=66., new_position_z=.5))
                    result = await task
                self.assertEqual(result.status, {"land": "reached", "replace": "unknown", "stop": "stopped"}[outcome])
                self.assertFalse(submitted)
                self.assertIsNone(actor.route_signals.wake)

    async def test_2259_visibility_uses_the_bound_target_for_rays_and_between_slices(self):
        from endpilot import AnyGoal, EntityVisibilityGoal
        from endpilot._navigation_goals import _VisibilityScanBudget

        bot = self.bot(protocol=2259)
        wire = self.peer(bot)
        b = wire.protocol.binding
        with patch("endpilot.login.matches_vanilla_palette", return_value=True):
            await self.connect(bot, wire)
        actor, blocks = bot._live.movement, bot._live.blocks
        await self.applied(bot, wire, self.spawn(b, 80, kind="sheep", size=(.9, 1.3)),
                           self.move(b, 80, is_on_ground=True))
        goals = AnyGoal(tuple(EntityVisibilityGoal(-80, aim_offset=(0., .4, 0.), max_distance=3.,
                                                   expected_actor_type=kind)
                              for kind in (None, "minecraft:pig", "minecraft:sheep")))
        bound = actor._navigation_instances(goals)
        def points():
            return actor._navigation_goal(blocks, goals, bound).moving_points()

        self.assertEqual(points(), (None, None, (4., 64.4, 3.)))
        with patch.object(blocks, "_outline_at", return_value=((), False)):
            state = actor._navigation_goal(blocks, goals, bound, visibility_budget=_VisibilityScanBudget(32))
            self.assertTrue(state.check((2, 64, 3))[0])
            self.assertFalse(state.children[2].check((0, 64, 3))[0])
        await self.applied(bot, wire, b.RemoveActorPacket(entity_id=-80),
                           self.spawn(b, 80, kind="sheep", size=(.9, 1.3)),
                           self.move(b, 80, is_on_ground=True))
        self.assertIsNotNone(bot.observed_navigation_target(80))
        self.assertEqual(points(), (None, None, None))

    async def test_2259_sheep_death_does_not_rebind_an_existing_near_goal(self):
        from endpilot import EntityNearGoal
        bot=self.bot(protocol=2259)
        wire=self.peer(bot)
        b=wire.protocol.binding
        with patch("endpilot.login.matches_vanilla_palette",return_value=True):
            await self.connect(bot,wire)
        rid=80
        goal=EntityNearGoal(-rid,1.25,expected_actor_type="minecraft:sheep")
        await self.applied(bot,wire,self.spawn(b,rid,kind="sheep",size=(.9,1.3)),
                           self.move(b,rid,is_on_ground=True))
        prior=bot.observed_navigation_target(rid)
        self.assertIsNotNone(prior)
        movement=bot._live.movement
        bound=movement._navigation_instances(goal)
        self.assertEqual(movement._navigation_entity_feet(goal,bound),prior.feet_position)
        await self.applied(bot,wire,b.ActorEventPacket(runtime_id=rid,event_id=b.ActorEvent.DEATH))
        self.assertIsNone(bot.observed_navigation_target(rid))
        self.assertIsNone(movement._navigation_entity_feet(goal,bound))
        await self.applied(bot,wire,b.RemoveActorPacket(entity_id=-rid),
                           self.spawn(b,rid,kind="sheep",size=(.9,1.3)),self.move(b,rid,is_on_ground=True))
        current=bot.observed_navigation_target(rid)
        self.assertIsNotNone(current)
        self.assertFalse(prior.entity.same_actor(current.entity))
        self.assertIsNone(movement._navigation_entity_feet(goal,bound))
        self.assertEqual(movement._navigation_entity_feet(goal,movement._navigation_instances(goal)),
                         current.feet_position)

    async def test_2259_single_axis_extension_does_not_extend_zombie_geometry(self):
        bot=self.bot(protocol=2259)
        wire=self.peer(bot)
        b=wire.protocol.binding
        with patch("endpilot.login.matches_vanilla_palette",return_value=True):
            await self.connect(bot,wire)
        await self.applied(bot,wire,self.spawn(b,80,kind="zombie",size=(.6,1.9)),
                           self.move(b,80,is_on_ground=True))
        self.assertIsNotNone(bot.observed_entity_geometry(80).bounding_box)
        await self.applied(bot,wire,self.move(b,80,is_on_ground=True,new_position_z=3.25))
        self.assertIsNone(bot.observed_entity_geometry(80).bounding_box)
        self.assertIsNone(bot.observed_navigation_target(80))

    async def test_attack_guard_sees_motion_received_while_waiting_for_position(self):
        import asyncio
        bot = self.bot()
        wire = self.peer(bot)
        b = wire.protocol.binding
        await self.connect(bot, wire)
        await self.applied(bot, wire, self.spawn(b, 80, kind="pig", size=(.9, .9)),
                           self.move(b, 80, is_on_ground=True))
        def grounded():
            return bot.observed_navigation_target(80) is not None

        self.assertTrue(grounded())
        attempt = asyncio.create_task(bot.attack_entity(80, attack_guard=grounded))
        await asyncio.sleep(0)
        self.assertFalse(attempt.done())
        await self.applied(bot, wire, self.move(b, 80, is_on_ground=False, new_position_y=64.25),
                           b.MovePlayerPacket(player_id=core.PLAYER, pos=b.Vec3(x=4., y=65.62, z=2.),
                                              rot=b.Vec2(), on_ground=True, reset_position=0))
        with self.assertRaisesRegex(RuntimeError, "attack guard refused"):
            await asyncio.wait_for(attempt, 1.)
        self.assertFalse(any(isinstance(p, b.InventoryTransactionPacket) for p in wire.sent))
        await self.applied(bot, wire, self.move(b, 80, is_on_ground=True, new_position_y=64.))
        await bot.attack_entity(80, attack_guard=grounded)
        self.assertEqual(sum(isinstance(p, b.InventoryTransactionPacket) for p in wire.sent), 1)
