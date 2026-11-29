import asyncio
from dataclasses import FrozenInstanceError
import unittest

from endpilot import Bot, ForwardInput, PredictionStep

import test_flight as flight_cases
import test_scheduled_input as scheduled


class PredictionStepTests(unittest.IsolatedAsyncioTestCase):
    join = scheduled.ScheduledInputTests.join
    observe = scheduled.ScheduledInputTests.observe
    teleport = scheduled.ScheduledInputTests.teleport

    async def setup_bot(self, **options):
        bot = Bot(**options)
        clock = scheduled.ManualClock()
        self.enterContext(clock.patch_scheduler())
        wire = await self.join(bot)
        self.addAsyncCleanup(bot.close)
        return bot, wire, clock

    async def position(self, bot, wire):
        b = bot.protocol.binding
        await self.observe(bot, wire, b.MovePlayerPacket(
            player_id=1, on_ground=True, pos=b.Vec3(x=0.5, y=101.62, z=0.5),
        ))

    async def terrain(self, bot, wire):
        b = bot.protocol.binding
        await self.observe(bot, wire, b.SubChunkPacket(
            dimension_type=0, center_pos=b.SubChunkPos(x=0, y=6, z=0),
            sub_chunk_data=[b.SubChunkPacket.SubChunkPacketData(
                result=b.SubChunkPacket.SubChunkRequestResult.SUCCESS_ALL_AIR,
            )],
        ))
        await self.observe(bot, wire, b.UpdateBlockPacket(
            pos=b.BlockPos(x=0, y=99, z=0), runtime_id=3317,  # Sequential vanilla stone.
        ))

    async def start_wait(self, bot, count=1):
        task = asyncio.create_task(bot.wait_for_prediction_steps(count, timeout=2))
        self.addAsyncCleanup(self.finish_task, task)
        await asyncio.sleep(0)
        return task

    async def finish_task(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_only_counts_known_committed_stand_jump_and_following_frame(self):
        bot, wire, clock = await self.setup_bot()
        observed, submitted = [], []
        stop = bot.subscribe_prediction_steps(observed.append)
        bot.subscribe_movement_inputs(submitted.append)
        waiting = await self.start_wait(bot, count=2)
        await clock.wake_at(50)
        self.assertEqual((submitted, observed), ([], []))
        ack = asyncio.create_task(bot.wait_for_position_sync(timeout=1))
        self.teleport(wire, (0.5, 101.62, 0.5))
        await ack
        await clock.wake_at(100)
        await clock.wake_at(150)
        self.assertIn("HANDLED_TELEPORT", submitted[0].input_flags)
        self.assertEqual(len(submitted), 2)
        self.assertEqual(observed, [])
        self.assertFalse(waiting.done())

        await self.terrain(bot, wire)
        self.teleport(wire, (0.5, 101.62, 0.5))
        await self.observe(bot, wire, bot.protocol.binding.SetTimePacket())
        await clock.wake_at(200)
        self.assertIn("HANDLED_TELEPORT", submitted[-1].input_flags)
        self.assertEqual(observed, [])
        await clock.wake_at(250)
        first, = observed
        self.assertEqual(first, PredictionStep(submitted[-1].client_tick, submitted[-1].position))
        self.assertEqual(submitted[-1].pos_delta, (0.0, 0.0, 0.0))
        self.assertFalse(waiting.done())
        tick = await bot.jump()
        self.assertIs(await waiting, observed[-1])
        self.assertEqual(observed[-1].input_tick, tick)
        self.assertAlmostEqual(observed[-1].position[1] - first.position[1], 0.42)
        await clock.wake_at(300)
        self.assertGreater(observed[-1].position[1], observed[-2].position[1])
        with self.assertRaises(FrozenInstanceError):
            first.input_tick = 9
        stop()
        stop()
        await clock.wake_at(350)
        self.assertEqual(len(observed), 3)

    async def test_prediction_wait_ignores_paused_frames_and_resumes_at_the_latest_pose(self):
        bot, wire, clock = await self.setup_bot()
        await self.position(bot, wire)
        await scheduled.ScheduledInputTests().prepare_stationary_jump(bot, wire)
        steps, landings, submitted, acknowledgements = [], [], [], []
        bot.subscribe_prediction_steps(steps.append)
        bot.subscribe_predicted_landings(landings.append)
        bot.subscribe_movement_inputs(submitted.append)
        bot.subscribe_teleport_acknowledgements(acknowledgements.append)

        waiting = await self.start_wait(bot, count=3)
        await clock.wake_at(50)
        self.assertEqual([step.input_tick for step in steps], [1])
        await bot.set_movement_prediction_enabled(False)
        await clock.wake_at(100)
        self.teleport(wire, (0.625, 101.62, 0.5))
        await self.observe(bot, wire, bot.protocol.binding.SetTimePacket())
        await clock.wake_at(150)
        await clock.wake_at(200)
        self.assertFalse(waiting.done())
        self.assertEqual(landings, [])
        self.assertEqual([step.input_tick for step in steps], [1])
        self.assertEqual([frame.client_tick for frame in submitted], [1, 2, 3, 4])
        self.assertTrue(all(frame.pos_delta == (0, 0, 0) for frame in submitted[1:]))
        self.assertEqual([ack.client_tick for ack in acknowledgements], [3])
        self.assertEqual([frame.position[0] for frame in submitted], [0.5, 0.5, 0.625, 0.625])
        with self.assertRaisesRegex(RuntimeError, "prediction is disabled"):
            await bot.jump()

        await bot.set_movement_prediction_enabled(True)
        await clock.wake_at(250)
        self.assertFalse(waiting.done())
        await clock.wake_at(300)
        step = await waiting
        self.assertEqual([event.input_tick for event in steps], [1, 5, 6])
        self.assertIs(step, steps[-1])
        self.assertEqual(step.position, submitted[-1].position)

        launch = await bot.jump()
        for moment in range(350, 950, 50):
            await clock.wake_at(moment)
        self.assertEqual([(event.jump_tick, event.landing_tick) for event in landings], [(launch, launch + 11)])
        self.assertEqual(landings[0].feet_position[0], 0.625)

    async def test_transient_flight_during_final_jump_write_discards_both_observations(self):
        bot, wire, clock = await self.setup_bot()
        await self.position(bot, wire)
        await scheduled.ScheduledInputTests().prepare_stationary_jump(bot, wire)
        landings = []
        bot.subscribe_predicted_landings(landings.append)
        jump = await bot.jump()
        for moment in range(50, 550, 50):
            await clock.wake_at(moment)
        b = bot.protocol.binding
        flying = 1 << int(b.AbilitiesIndex.FLYING)
        steps, submitted = [], []
        bot.subscribe_prediction_steps(steps.append)
        bot.subscribe_movement_inputs(submitted.append)
        waiting = await self.start_wait(bot, count=2)
        entered, release = asyncio.Event(), asyncio.Event()

        async def suspend():
            entered.set()
            await release.wait()

        wire.before_send = suspend
        try:
            await clock.wake_at(550)
            await asyncio.wait_for(entered.wait(), 1)
            for state in (flying, 0):
                await self.observe(bot, wire, flight_cases.FlightTests.packet(b, 1, ("BASE", flying, state)))
                self.assertIs(bot.abilities.flying, bool(state))
        finally:
            release.set()
            wire.before_send = None
        await asyncio.sleep(0)
        self.assertEqual([frame.client_tick for frame in submitted], [jump + 11])
        self.assertEqual((steps, landings), ([], []))
        self.assertFalse(waiting.done())
        await clock.wake_at(600)
        self.assertFalse(waiting.done())
        await clock.wake_at(650)
        self.assertIs(await waiting, steps[-1])
        self.assertEqual([event.input_tick for event in steps], [jump + 12, jump + 13])
        self.assertEqual(landings, [])

    async def test_register_during_send_and_publish_only_after_state_writeback(self):
        bot, wire, _ = await self.setup_bot()
        await self.position(bot, wire)
        await self.terrain(bot, wire)
        b = bot.protocol.binding
        flying = 1 << int(b.AbilitiesIndex.FLYING)
        grounded = flight_cases.FlightTests.packet(b, 1, ("BASE", flying, 0))
        await self.observe(bot, wire, grounded)
        submitted, predicted, contexts = [], [], []
        loop = asyncio.get_running_loop()
        handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: contexts.append(context))
        self.addCleanup(loop.set_exception_handler, handler)
        bot.subscribe_movement_inputs(lambda _input: submitted.append(bot.movement_state.feet_position))
        gate, entered = asyncio.Event(), asyncio.Event()

        async def hold():
            entered.set()
            await gate.wait()

        def fail(_step):
            raise ValueError("prediction observer failed")

        wire.before_send = hold
        jumping = asyncio.create_task(bot.jump())
        self.addAsyncCleanup(self.finish_task, jumping)
        await asyncio.wait_for(entered.wait(), 1)
        waiting = await self.start_wait(bot)
        bot.subscribe_prediction_steps(fail)
        bot.subscribe_prediction_steps(lambda step: predicted.append((step, bot.movement_state.feet_position)))
        await self.observe(bot, wire, grounded)
        await self.observe(bot, wire, grounded)
        self.assertEqual(submitted, [])
        self.assertEqual(predicted, [])
        gate.set()
        tick = await jumping
        step = await waiting
        self.assertIs(predicted[0][0], step)
        self.assertEqual(tick, step.input_tick)
        self.assertEqual(predicted[0][1][1], step.position[1] - 1.62)
        self.assertAlmostEqual(predicted[0][1][1] - submitted[0][1], 0.42)
        self.assertEqual(str(contexts[0]["exception"]), "prediction observer failed")

    async def test_transient_loss_of_ordinary_pose_invalidates_in_flight_prediction(self):
        for kind in ("flying", "gliding", "riding"):
            with self.subTest(kind=kind):
                bot, wire, clock = await self.setup_bot()
                release = asyncio.Event()
                try:
                    await self.position(bot, wire)
                    await self.terrain(bot, wire)
                    b = bot.protocol.binding
                    if kind == "flying":
                        flying = 1 << int(b.AbilitiesIndex.FLYING)
                        before, after = (flight_cases.FlightTests.packet(b, 1, ("BASE", flying, value))
                                         for value in (0, flying))
                        observe_pose = lambda: bot.abilities.flying
                    elif kind == "gliding":
                        gliding = 1 << int(b.ActorFlags.GLIDING)
                        before, after = (b.SetActorDataPacket(id=1, packed_items=b.SynchedActorData.CopyableDataList(data=[
                            b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=value)),
                        ])) for value in (0, gliding))
                        observe_pose = lambda: bot.movement_state.gliding
                    else:
                        before, after = (b.SetActorLinkPacket(link=b.ActorLink(a=9, b=1, type=link))
                                         for link in (b.ActorLinkType.NONE, b.ActorLinkType.RIDING))
                        observe_pose = lambda: bot.vehicle is not None
                    await self.observe(bot, wire, before)
                    self.assertIs(observe_pose(), False)

                    predicted, submitted = [], []
                    bot.subscribe_prediction_steps(predicted.append)
                    bot.subscribe_movement_inputs(submitted.append)
                    waiting = await self.start_wait(bot, count=2)
                    entered = asyncio.Event()

                    async def suspend():
                        entered.set()
                        await release.wait()

                    wire.before_send = suspend
                    jumping = asyncio.create_task(bot.jump())
                    self.addAsyncCleanup(self.finish_task, jumping)
                    await asyncio.wait_for(entered.wait(), 1)
                    await self.observe(bot, wire, after)
                    self.assertIs(observe_pose(), True)
                    await self.observe(bot, wire, before)
                    self.assertIs(observe_pose(), False)
                    release.set()
                    self.assertEqual(await jumping, 1)
                    wire.before_send = None
                    self.assertEqual([frame.client_tick for frame in submitted], [1])
                    self.assertEqual(predicted, [])
                    if kind == "riding":
                        await self.position(bot, wire)
                    await clock.wake_at(50)
                    self.assertEqual([step.input_tick for step in predicted], [2])
                    self.assertFalse(waiting.done())
                    await clock.wake_at(100)
                    self.assertIs(await waiting, predicted[-1])
                    self.assertEqual([step.input_tick for step in predicted], [2, 3])
                finally:
                    release.set()
                    await bot.close()

    async def test_correction_pose_change_and_failure_do_not_publish(self):
        bot, wire, clock = await self.setup_bot()
        await self.position(bot, wire)
        await self.terrain(bot, wire)
        observed, submitted = [], []
        bot.subscribe_prediction_steps(observed.append)
        bot.subscribe_movement_inputs(submitted.append)
        b = bot.protocol.binding
        for invalidation in (
            b.CorrectPlayerMovePredictionPacket(pos=b.Vec3(x=0.5, y=101.62, z=0.5), on_ground=True, tick=1),
            b.SetActorDataPacket(id=1, packed_items=b.SynchedActorData.CopyableDataList(data=[
                b.DataItemEntry(id=0, payload=b.DataItemInt64Payload(value=1 << int(b.ActorFlags.SNEAKING))),
            ])),
        ):
            gate, entered = asyncio.Event(), asyncio.Event()

            async def hold():
                entered.set()
                await gate.wait()

            wire.before_send = hold
            submitting = asyncio.create_task(bot.set_sneaking(False))
            self.addAsyncCleanup(self.finish_task, submitting)
            await asyncio.wait_for(entered.wait(), 1)
            await self.observe(bot, wire, invalidation)
            gate.set()
            await submitting
            self.assertEqual(observed, [])

        async def fail():
            raise OSError("input transport failed")

        wire.before_send = fail
        with self.assertRaisesRegex(OSError, "input transport failed"):
            await bot.set_sneaking(False)
        self.assertEqual(observed, [])
        self.assertEqual(len(submitted), 2)
        wire.before_send = None
        await clock.wake_at(50)
        self.assertEqual([step.input_tick for step in observed], [submitted[-1].client_tick])

    async def test_external_forward_input_never_counts_even_on_known_terrain(self):
        bot, wire, clock = await self.setup_bot(input_source=lambda: ForwardInput(0, 0.05))
        await self.position(bot, wire)
        await self.terrain(bot, wire)
        observed, submitted = [], []
        bot.subscribe_prediction_steps(observed.append)
        bot.subscribe_movement_inputs(submitted.append)
        await clock.wake_at(50)
        self.assertEqual(len(submitted), 1)
        self.assertEqual(observed, [])

    async def test_flying_and_riding_suppress_ordinary_scheduled_frames(self):
        bot, wire, clock = await self.setup_bot()
        await self.position(bot, wire)
        await self.terrain(bot, wire)
        observed, submitted = [], []
        bot.subscribe_prediction_steps(observed.append)
        bot.subscribe_movement_inputs(submitted.append)
        b = bot.protocol.binding
        flying = 1 << int(b.AbilitiesIndex.FLYING)
        await self.observe(bot, wire, flight_cases.FlightTests.packet(b, 1, ("BASE", flying, flying)))
        self.assertIs(bot.abilities.flying, True)
        await clock.wake_at(50)
        self.assertEqual((len(submitted), observed), (1, []))
        await self.observe(bot, wire, flight_cases.FlightTests.packet(b, 1, ("BASE", flying, 0)))
        await self.observe(bot, wire, b.SetActorLinkPacket(link=b.ActorLink(a=9, b=1, type=b.ActorLinkType.RIDING)))
        self.assertIsNotNone(bot.vehicle)
        await clock.wake_at(100)
        self.assertEqual((len(submitted), observed), (2, []))
        await self.observe(bot, wire, b.SetActorLinkPacket(link=b.ActorLink(a=9, b=1, type=b.ActorLinkType.NONE)))
        await self.position(bot, wire)
        await clock.wake_at(150)
        self.assertEqual([step.input_tick for step in observed], [submitted[-1].client_tick])

    async def test_wait_validation_timeout_and_closed_session_wait_never_follow_rejoin(self):
        bot = Bot()
        self.assertIsNone(await bot.wait_for_prediction_steps(0))
        self.assertIsNone(await bot.wait_for_prediction_steps(-3))
        with self.assertRaisesRegex(TypeError, "callback must be synchronous"):
            bot.subscribe_prediction_steps(asyncio.sleep)
        for count in (True, 1.5, "1"):
            with self.assertRaisesRegex(TypeError, "count must be an integer"):
                await bot.wait_for_prediction_steps(count)
        with self.assertRaisesRegex(RuntimeError, "player has not joined"):
            await bot.wait_for_prediction_steps()
        bot, wire, _ = await self.setup_bot()
        with self.assertRaises(TimeoutError):
            await bot.wait_for_prediction_steps(timeout=0)
        old = []
        unsubscribe = bot.subscribe_prediction_steps(old.append)
        waiting = await self.start_wait(bot)
        b = bot.protocol.binding
        await self.observe(bot, wire, b.DisconnectPacket())
        with self.assertRaisesRegex(ConnectionError, "prediction session ended"):
            await asyncio.wait_for(waiting, 0.5)
        await bot.close()

        wire = await self.join(bot)
        await self.position(bot, wire)
        await self.terrain(bot, wire)
        current = []
        bot.subscribe_prediction_steps(current.append)
        unsubscribe()
        await bot.jump()
        self.assertEqual(old, [])
        self.assertEqual(len(current), 1)
